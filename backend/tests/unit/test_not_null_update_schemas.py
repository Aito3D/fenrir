"""Update schemas treat an explicit null for a NOT NULL column as "unchanged" (schemas/not_null.py).

The route tests are in tests/integration/test_patch_null_on_required_fields.py.
The guard below keeps every PATCH/PUT body that writes an ORM row on the mixin,
so a new route can't bring the 500 back.
"""

from fastapi.routing import APIRoute
from pydantic import Field

from backend.app.schemas.not_null import IgnoresNullForRequiredColumns, _table

# PATCH/PUT bodies that don't update a row of their own, and why.
NOT_A_ROW_UPDATE = {
    "AppSettingsUpdate": "key/value settings; rejects null itself",
    "SupplierUpdate": "rejects a null name itself with a 422 (its only NOT NULL field)",
    "ArchivePurgeSettings": "a setting, every field required",
    "TrashSettings": "a setting, every field required",
    "DisplaySettingsRequest": "SpoolBuddy device display, every field required",
    "ManyfoldConfigUpdate": "stored as settings",
    "CostCenterBudgetUpdateRequest": "replaces the budget rows as a whole",
    "AmsLabelBody": "upserts a label, every field required",
    "LabelTemplateIn": "replaces a saved label template as a whole, every field required",
    "LinkTagRequest": "links a tag through its own rules",
    "ThreeDfpSpoolLinkBody": "null deletes the 3DFP link row (#2981); no column is ever set to null",
    "ShoppingListItemStatusUpdate": "one required field",
    "ServiceTimeBody": "a setting, replaced as a whole",
    "ExternalLinkReorder": "a list of ids",
    "ExternalLinkBadgeSet": "an app's count for its links, every field required",
    "SlicerSettingUpdate": "a Bambu Cloud setting, not a database row",
    "SpoolmanInventoryUpdate": "a Spoolman spool, not a database row",
    "SpoolWeightUpdate": "a Spoolman spool, not a database row",
    "SpoolTagLinkRequest": "a Spoolman spool, not a database row",
    "SpoolmanFilamentPatch": "a Spoolman filament, not a database row",
    "ContactBody": "Fenrir: an order's Zoho contact (order board), not a database row",
    # Fenrir: these keep their own null handling. Several refuse an explicit null
    # with a 422 on purpose (description, revision status, preset filename), and
    # for TaskLinkRequest a null project_id means "unlink".
    "CalculatorFilamentUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "CalculatorPrinterUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "CalculatorDefaultsUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "TaskLinkRequest": "Fenrir: null project_id unlinks the task",
    "AitoTaskUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "AitoProjectMove": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "AitoProjectUpdate": "Fenrir: refuses an explicit null description itself (422)",
    "AitoClientTransfer": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "AitoClientEdit": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "AitoFlagUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "AitoPriorityUpdate": "Fenrir: one required field; an explicit null fails the Literal with a 422",
    "AitoDueDateUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "AitoContactedUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "AitoWatchUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "InboxPreferencesUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "ProjectPageUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "FilamentPresetUpdate": "Fenrir: refuses an explicit null filename itself",
    "HourSettingsUpdate": "a setting, its one field required (a null fails the 422 range check)",
    "HourMachineUpdate": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "ProjectItemRename": "Fenrir: keeps its own null handling (unchanged by the 2026-10-17 merge)",
    "ProjectRevisionUpdate": "Fenrir: refuses an explicit null status itself",
    "AitoTaskReorder": "a list of task ids",
    "TaskDeliveriesRequest": "replaces an Aito task's delivery rows as a whole",
    "ZohoContactPatch": "a Zoho Books contact, not a database row",
    "Body_update_reference_label_api_v1_printers__printer_id__camera_plate_detection_references__index__put": (
        "plate-detection reference labels live in a JSON file, not a row"
    ),
    "FilamentProfileDefaultWrite": "replaces a default as a whole; its validator reads a null key field as empty",
    "OrderBoardSettingsBody": "Fenrir: stored as settings, every field required",
    "LinesBody": "a Zoho Books order edit, not a database row",
    "ParcelEditBody": "a Zoho Books parcel edit, not a database row",
    "QuoteEditBody": "a Zoho Books quote edit, not a database row",
    "AitoTaxUpdate": "Fenrir: a tax choice applied through its own rules, every field required or defaulted",
    "Targets": "Fenrir: filament-tree targets, stored as a setting, every field required",
    "NodeUpdate": "Fenrir: a filament-tree node edit, null coordinates pick the node level",
    "TreeUpdate": "Fenrir: null skip_02 means auto; a null source field keeps the current one",
    "ColorUpdate": "Fenrir: name required; a null hex keeps the current colour",
    "LaborBody": "Fenrir: the revenue labour list, stored as a setting and replaced as a whole",
    "FixedAccountsBody": "Fenrir: the 3D share of Zoho's expense accounts, a setting replaced as a whole",
    "DepreciationBody": "Fenrir: the selected Zoho fixed assets, stored as a setting and replaced as a whole",
}


def test_every_row_update_body_ignores_null_for_required_columns():
    from backend.app.main import app

    unguarded = []
    for route in app.routes:
        if not (isinstance(route, APIRoute) and route.methods & {"PATCH", "PUT"} and route.body_field):
            continue
        schema = route.body_field.field_info.annotation
        if not isinstance(schema, type) or not hasattr(schema, "model_fields"):
            continue  # a list or dict body
        if issubclass(schema, IgnoresNullForRequiredColumns) or schema.__name__ in NOT_A_ROW_UPDATE:
            continue
        unguarded.append(f"{schema.__name__} ({route.path})")
    assert unguarded == []


def test_every_declared_table_exists():
    from backend.app.main import app

    tables = {
        route.body_field.field_info.annotation.__orm_table__
        for route in app.routes
        if isinstance(route, APIRoute)
        and route.body_field
        and isinstance(route.body_field.field_info.annotation, type)
        and issubclass(route.body_field.field_info.annotation, IgnoresNullForRequiredColumns)
    }
    assert tables
    for name in tables:
        _table(name)  # raises KeyError for a misspelt table


class _PlugUpdate(IgnoresNullForRequiredColumns):
    __orm_table__ = "smart_plugs"

    name: str | None = None  # NOT NULL column
    username: str | None = None  # nullable column
    note_for_client: str | None = None  # no column at all
    # NOT NULL column; routes write it under the field name, clients may send the alias
    off_delay_minutes: int | None = Field(default=None, alias="offDelay")


def test_null_for_a_not_null_column_counts_as_not_sent():
    update = _PlugUpdate(name=None, username="x")
    assert update.model_dump(exclude_unset=True) == {"username": "x"}


def test_null_for_a_nullable_column_clears_it():
    update = _PlugUpdate(username=None)
    assert update.model_dump(exclude_unset=True) == {"username": None}


def test_null_for_a_field_with_no_column_is_left_alone():
    assert _PlugUpdate(note_for_client=None).note_for_client is None


def test_a_field_sent_under_its_alias_is_checked_by_its_column():
    assert _PlugUpdate.model_validate({"offDelay": None}).model_dump(exclude_unset=True) == {}


def test_leaving_a_field_out_is_not_null():
    assert _PlugUpdate.model_validate({"username": "x"}).model_dump(exclude_unset=True) == {"username": "x"}
