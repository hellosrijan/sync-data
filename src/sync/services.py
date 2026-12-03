"""apply(): the one place every inbound change goes through (design §7-9, build-plan 2.1-2.4).

Pure Postgres: no network, no Salesforce client, no Redis.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from sync.models import ChangeEvent, Contact, Customer, FieldChange, Outbox

# "catch-up" is treated exactly like "salesforce" everywhere (AC-2.1.1).
SF_SOURCES = frozenset({"salesforce", "catch-up"})
MODELS = {"Customer": Customer, "Contact": Contact}


class UnknownRecord(LookupError):
    """A portal change or a Salesforce update names a record that does not exist. Raised rather
    than silently created (DEFAULTED, AC-2.1.2c); the transaction rolls back, so the ChangeEvent
    is not kept and a retry is not misreported as a duplicate."""


@dataclass(frozen=True)
class Change:
    source: str  # "salesforce" | "catch-up" | "portal"
    event_id: str
    object_type: str  # "Customer" | "Contact"
    record_ref: str | int  # salesforce_id (str) for salesforce/catch-up, pk (int) for portal
    occurred_at: datetime  # timezone-aware
    actor: str
    fields: dict[str, Any]
    operation: str  # "create" | "update"


@dataclass(frozen=True)
class Result:
    outcome: str  # "applied" | "no_change" | "duplicate" | "echo"
    applied_fields: list[str] = field(default_factory=list)


def apply(change: Change) -> Result:
    """
    Whether a change comes from the portal or from Salesforce, apply() must be fully atomic to maintain data consistency:
        1. Deduplication Check: It records the incoming event_id in ChangeEvent. If another thread/request tries to process the exact same event concurrently, 
                                the unique database constraint triggers an IntegrityError, which rolls back safely.
        2. Row Locking: It acquires a pessimistic database lock (SELECT ... FOR UPDATE) on the target record (_lock_record) 
                                so concurrent webhooks or portal edits cannot race and corrupt state or lose field updates.
        3. Audit History & State Integrity: Writing history (FieldChange), updating field metadata (field_meta), updating the record, 
                                and upserting into the outbox must all succeed together or fail together. If an exception occurs halfway through, 
                                the transaction rolls back entirely, preventing partial/corrupted sync states.
    """
    with transaction.atomic():
        try:
            # Savepoint, so a duplicate's IntegrityError doesn't poison the outer transaction.
            with transaction.atomic():
                ChangeEvent.objects.create(event_id=change.event_id, source=change.source)
        except IntegrityError:
            return Result(outcome="duplicate")

        record, created = _lock_record(change)

        #  Returns True if the event comes from Salesforce (SF_SOURCES) and the actor matches our designated integration user 
        if _is_echo(change):
            for name, value in change.fields.items():
                _write_history(change, record, name, value, FieldChange.Status.ECHO) # Logs who made the change, when it occurred, its source, and its status 
                if _is_newer(change, record, name):  # don't let a late echo overwrite a newer real value
                    meta = record.field_meta.get(name, {})
                    meta["sf_value"] = value
                    record.field_meta[name] = meta
            record.save(update_fields=["field_meta"])
            return Result(outcome="echo")

        applied_fields = []
        for name, value in _changed_fields(change, record).items():
            is_newer = _is_newer(change, record, name)
            status = FieldChange.Status.APPLIED if is_newer else FieldChange.Status.SUPERSEDED
            _write_history(change, record, name, value, status)
            if is_newer:
                _apply_field(change, record, name, value)
                applied_fields.append(name)

        if created or (change.source == "portal" and change.operation == "create" and not record.created_by):
            record.created_by = change.actor
        if applied_fields:
            record.updated_by = change.actor
        if created or applied_fields:
            if isinstance(record, Contact) and record.customer_salesforce_id is None:
                record.customer_salesforce_id = ""
            record.save() # Save the record in the change type model.
            if change.object_type == "Customer" and record.salesforce_id:
                # When customer arrives, link waiting contacts (build-plan 3.1.4)
                Contact.objects.filter(
                    customer_salesforce_id=record.salesforce_id,
                    customer__isnull=True,
                ).update(customer=record)

        if change.source == "portal" and applied_fields:
            _upsert_outbox_row(change.object_type, record.pk, applied_fields, change.operation)

            def _notify_outbound():
                try:
                    from sync.tasks import send_outbound
                    send_outbound.send()
                except Exception:
                    pass

            transaction.on_commit(_notify_outbound)

        return Result(outcome="applied" if applied_fields else "no_change", applied_fields=applied_fields)


def _is_echo(change: Change) -> bool:
    return change.source in SF_SOURCES and change.actor == settings.SALESFORCE_INTEGRATION_USER


def _lock_record(change: Change) -> tuple[Any, bool]:
    """Return (record, created). The row is locked FOR UPDATE until the transaction ends."""
    model = MODELS[change.object_type] # Customer or Contact model based on the change.object_type
    qs = model.objects.select_for_update() # Locks `MODELS` DB row untill the current transaction finishes.
    try:
        if change.source == "portal":
            return qs.get(pk=change.record_ref), False
        # An echo never creates a record: a create echo for an unknown id is an error, not a new row.
        if change.operation == "create" and not _is_echo(change):
            return qs.get_or_create(salesforce_id=change.record_ref)
        return qs.get(salesforce_id=change.record_ref), False
    except model.DoesNotExist as exc:
        raise UnknownRecord(f"{change.object_type} {change.record_ref!r} does not exist") from exc


def _changed_fields(change: Change, record: Any) -> dict[str, Any]:
    if change.source == "portal":
        return change.fields
    # Compare with the last value Salesforce sent for the field, not the current column (design §7).
    # A field with no sf_value yet counts as changed.
    changed = {}
    for name, value in change.fields.items():
        meta = record.field_meta.get(name, {})
        if "sf_value" not in meta or meta["sf_value"] != value:
            changed[name] = value
    return changed


def _is_newer(change: Change, record: Any, name: str) -> bool:
    stored = record.field_meta.get(name, {}).get("at")
    if stored is None:
        return True
    stored_at = datetime.fromisoformat(stored)  # stored as ISO string in JSON
    if change.occurred_at == stored_at:
        return change.source in SF_SOURCES  # exact tie: Salesforce wins (design §7)
    return change.occurred_at > stored_at


def _write_history(change: Change, record: Any, name: str, value: Any, status: str) -> None:
    """Create a FieldChange audit log entry for the given field modification."""
    if value is None:
        val_str = None
    elif isinstance(value, Customer):
        val_str = value.salesforce_id or str(value.pk)
    else:
        val_str = str(value)

    FieldChange.objects.create(
        object_type=change.object_type,
        record_id=record.pk,
        field=name,
        value=val_str,
        actor=change.actor,
        source=change.source,
        occurred_at=change.occurred_at,
        status=status,
        event_id=change.event_id,
    )


def _apply_field(change: Change, record: Any, name: str, value: Any) -> None:
    """Apply a field change to a record, updating its metadata and model attributes.

    Handles special logic for Contact.customer relationships from both Salesforce
    and portal sources, maintains field metadata (timestamps, sources, sf_values),
    and sets Django model attributes while handling null constraints.
    """
    old = record.field_meta.get(name, {})
    meta = {"at": change.occurred_at.isoformat(), "source": change.source, "by": change.actor}
    if change.source in SF_SOURCES:
        meta["sf_value"] = value
    elif "sf_value" in old:  # portal edit: keep what Salesforce last sent
        meta["sf_value"] = old["sf_value"]
    record.field_meta[name] = meta

    if change.object_type == "Contact" and name == "customer":
        if change.source in SF_SOURCES:
            sf_cust_id = str(value) if value is not None else ""
            record.customer_salesforce_id = sf_cust_id
            if sf_cust_id:
                record.customer = Customer.objects.filter(salesforce_id=sf_cust_id).first()
            else:
                record.customer = None
            meta["sf_value"] = sf_cust_id
        else:
            if isinstance(value, Customer):
                record.customer = value
                record.customer_salesforce_id = value.salesforce_id or ""
            elif value:
                cust = Customer.objects.filter(pk=value).first()
                record.customer = cust
                record.customer_salesforce_id = cust.salesforce_id if cust else ""
            else:
                record.customer = None
                record.customer_salesforce_id = ""
    else:
        try:
            field_obj = record._meta.get_field(name)
        except FieldDoesNotExist:
            return

        if value is None and getattr(field_obj, "null", False) is False:
            if hasattr(field_obj, "get_internal_type") and field_obj.get_internal_type() in (
                "CharField",
                "TextField",
                "EmailField",
            ):
                value = ""
        setattr(record, name, value)


def _upsert_outbox_row(object_type: str, record_id: int, applied_fields: list[str], operation: str) -> None:
    """Create or update an outbox row for pending outbound sync operations."""
    row, created = Outbox.objects.get_or_create(
        object_type=object_type,
        record_id=record_id,
        state=Outbox.State.PENDING,
        defaults={"operation": operation, "fields": sorted(applied_fields), "next_attempt_at": timezone.now()},
    )
    if not created:  # merge; `operation` is not touched, so a pending create stays a create
        row.fields = sorted(set(row.fields) | set(applied_fields))
        row.save(update_fields=["fields"])
