"""Maintenance tracking schemas."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.app.schemas.not_null import IgnoresNullForRequiredColumns

INTERVAL_TYPE_PATTERN = "^(hours|days|prints|grams)$"


# Maintenance Type schemas
class MaintenanceTypeBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = None
    default_interval_hours: float = Field(default=100.0, ge=1.0)
    # "hours" = print hours, "days" = calendar days, "prints" = number of prints,
    # "grams" = grams of filament printed (#3086)
    interval_type: str = Field(default="hours", pattern=INTERVAL_TYPE_PATTERN)
    icon: str | None = None
    wiki_url: str | None = None  # Documentation link for custom types


class MaintenanceTypeCreate(MaintenanceTypeBase):
    pass


class MaintenanceTypeUpdate(IgnoresNullForRequiredColumns):
    __orm_table__ = "maintenance_types"
    name: str | None = None
    description: str | None = None
    default_interval_hours: float | None = Field(default=None, ge=1.0)
    interval_type: str | None = Field(default=None, pattern=INTERVAL_TYPE_PATTERN)
    icon: str | None = None
    wiki_url: str | None = None


class MaintenanceTypeResponse(MaintenanceTypeBase):
    id: int
    is_system: bool
    created_at: datetime

    class Config:
        from_attributes = True


# Printer Maintenance schemas
class PrinterMaintenanceBase(BaseModel):
    printer_id: int
    maintenance_type_id: int
    custom_interval_hours: float | None = None
    enabled: bool = True


class PrinterMaintenanceUpdate(IgnoresNullForRequiredColumns):
    __orm_table__ = "printer_maintenance"
    custom_interval_hours: float | None = None
    custom_interval_type: str | None = Field(default=None, pattern=INTERVAL_TYPE_PATTERN)
    enabled: bool | None = None


class PrinterMaintenanceResponse(BaseModel):
    id: int
    printer_id: int
    maintenance_type_id: int
    maintenance_type: MaintenanceTypeResponse
    custom_interval_hours: float | None
    enabled: bool
    last_performed_at: datetime | None
    last_performed_hours: float
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# Maintenance History schemas
class MaintenanceHistoryBase(BaseModel):
    notes: str | None = None


class MaintenanceHistoryResponse(MaintenanceHistoryBase):
    id: int
    printer_maintenance_id: int
    performed_at: datetime
    hours_at_maintenance: float

    class Config:
        from_attributes = True


# Combined status response for frontend
class MaintenanceStatus(BaseModel):
    """Maintenance status for a printer with calculated values."""

    id: int
    printer_id: int
    printer_name: str
    printer_model: str | None  # For model-specific documentation links
    maintenance_type_id: int
    maintenance_type_name: str
    maintenance_type_icon: str | None
    maintenance_type_wiki_url: str | None  # Custom wiki URL for the type
    enabled: bool
    # Interval configuration
    interval_hours: float  # custom or default (hours for print-based, days for time-based)
    interval_type: str  # "hours", "days", "prints" or "grams"
    # For print-hour based maintenance
    current_hours: float  # total print hours for printer
    hours_since_maintenance: float  # current - last_performed
    hours_until_due: float  # interval - hours_since (for hours type)
    # For time-based maintenance
    days_since_maintenance: float | None  # days since last performed
    days_until_due: float | None  # for days type
    # For the counted types (#3086): prints, or grams of filament, since the
    # task was last done (or set up), and what is left of the interval.
    count_since_maintenance: float | None = None
    count_until_due: float | None = None
    # Status flags
    is_due: bool  # hours_until_due <= 0 OR days_until_due <= 0
    is_warning: bool  # within 10% of interval
    last_performed_at: datetime | None


class PrinterMaintenanceOverview(BaseModel):
    """Overview of all maintenance items for a printer."""

    printer_id: int
    printer_name: str
    printer_model: str | None  # For model-specific documentation links
    total_print_hours: float
    maintenance_items: list[MaintenanceStatus]
    due_count: int
    warning_count: int


# Generous: the endpoint took notes of any length before the maintenance log,
# and automations (Home Assistant) post whole reports; this only bounds a row.
MAINTENANCE_NOTES_MAX_LENGTH = 10000


class PerformMaintenanceRequest(BaseModel):
    """Request to mark maintenance as performed."""

    # The optional comment logged with the reset.
    notes: str | None = Field(default=None, max_length=MAINTENANCE_NOTES_MAX_LENGTH)

    @field_validator("notes", mode="before")
    @classmethod
    def _trim_notes(cls, value: object) -> object:
        """Trimmed before the length check, so surrounding whitespace never
        counts against the limit; blank is no comment."""
        if isinstance(value, str):
            return value.strip() or None
        return value


class MaintenanceLogEntryResponse(BaseModel):
    """One reset in a printer's maintenance log."""

    id: int
    printer_id: int | None  # None once the printer is deleted
    printer_name: str
    maintenance_type_id: int | None  # None once the custom task is deleted
    maintenance_type_name: str
    hours_at_maintenance: float
    notes: str | None
    performed_by_id: int | None
    performed_by_username: str | None  # None when authentication was off
    performed_at: datetime

    class Config:
        from_attributes = True


class MaintenanceLogPage(BaseModel):
    items: list[MaintenanceLogEntryResponse]
    total: int


# Printer hours history (Maintenance → Hours tab)
MAX_HOURS = 200_000.0


class HourMachineOut(BaseModel):
    id: int
    printer_id: int | None
    name: str
    model: str | None
    retired: bool
    current_hours: float | None  # Fenrir's live counter; None for retired machines
    trust: Literal["calibrated", "drifting", "uncalibrated"] | None = None  # None when retired
    last_drift_hours: float | None = None
    calibrated_at: datetime | None = None
    counter_raw_hours: float | None = None  # runtime only, without the baseline offset
    next_service_hours: float | None = None  # only for calibrated / drifting counters
    purchase_price: float | None = None
    purchase_date: date | None = None
    added_on: date | None = None


class HourReadingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    machine_id: int
    reading_date: date
    hours: float
    source: Literal["manual", "auto"]
    raw_hours: float | None = None


class HourEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    machine_id: int
    event_date: date
    kind: str
    label: str
    source_id: int | None = None


class HoursOverview(BaseModel):
    today: date  # the server's date — the UI's "today" for defaults and the recalibration rule
    machines: list[HourMachineOut]
    readings: list[HourReadingOut]
    events: list[HourEventOut] = []
    reading_interval_days: int = 90
    due_machine_ids: list[int] = []


class HourReadingEntry(BaseModel):
    machine_id: int
    hours: float | None = Field(default=None, ge=0, le=MAX_HOURS)  # None deletes that cell


class HourReadingBatch(BaseModel):
    reading_date: date
    entries: list[HourReadingEntry] = Field(..., min_length=1, max_length=500)


class HourMachineCreate(BaseModel):
    key: str = Field(..., min_length=1, max_length=100)  # the paste column header; readings refer to it
    name: str = Field(..., min_length=1, max_length=100)
    model: str | None = Field(default=None, max_length=50)


class HourImportReading(BaseModel):
    machine_id: int | None = None
    key: str | None = Field(default=None, max_length=100)
    reading_date: date
    hours: float = Field(..., ge=0, le=MAX_HOURS)


class HourImportBody(BaseModel):
    new_machines: list[HourMachineCreate] = Field(default_factory=list, max_length=200)
    readings: list[HourImportReading] = Field(..., min_length=1, max_length=20000)


class HourImportResult(BaseModel):
    machines_created: int
    readings_written: int


class HourMachineUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    model: str | None = Field(default=None, max_length=50)
    purchase_price: float | None = Field(default=None, ge=0)
    purchase_date: date | None = None


class HourEventCreate(BaseModel):
    event_date: date
    label: str = Field(min_length=1, max_length=200)


class HourSettingsUpdate(BaseModel):
    reading_interval_days: int = Field(ge=7, le=365)
