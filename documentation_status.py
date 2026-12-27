"""Shared documentation-status rules for texture records and SQLite queries."""

from __future__ import annotations

import re
from typing import Any


DOCUMENTATION_STATUSES = (
    "Confirmed",
    "Suggested",
    "Partially documented",
    "Undocumented",
)


def documentation_status(
    record: dict[str, Any] | None,
    *,
    confirmed_association: bool = False,
    suggested_association: bool = False,
    confirmed_category: bool = False,
    suggested_category: bool = False,
) -> str:
    """Classify authored, proposed, partial, or missing documentation."""
    record = record or {}
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    description = bool(str(record.get("description") or "").strip())
    generated_description = (
        description
        and metadata.get("description_origin") == "folder_filename_suggestion"
    )
    authored_description = description and not generated_description

    for key in ("categories",):
        for item in record.get(key) or ():
            if isinstance(item, dict):
                if item.get("confirmation_status") == "confirmed":
                    confirmed_category = True
                elif item.get("confirmation_status"):
                    suggested_category = True
    for key in ("entity_associations", "entities"):
        for item in record.get(key) or ():
            if isinstance(item, dict):
                if item.get("confirmation_status") == "confirmed":
                    confirmed_association = True
                elif item.get("confirmation_status"):
                    suggested_association = True

    if authored_description or confirmed_association or confirmed_category:
        return "Confirmed"
    if (
        generated_description or suggested_association or suggested_category
    ):
        return "Suggested"
    if metadata.get("display_name") or record.get("display_name") or record.get("tags"):
        return "Partially documented"
    return "Undocumented"


def documentation_status_sql(alias: str = "t") -> str:
    """Return the SQLite CASE expression matching :func:`documentation_status`."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias):
        raise ValueError("A simple SQL table alias is required.")
    authored = (
        f"(TRIM({alias}.description)!='' AND COALESCE(json_extract("
        f"{alias}.metadata_json,'$.description_origin'),'')"
        "!=\"folder_filename_suggestion\")"
    )
    generated = (
        f"(TRIM({alias}.description)!='' AND COALESCE(json_extract("
        f"{alias}.metadata_json,'$.description_origin'),'')"
        "='folder_filename_suggestion')"
    )
    confirmed = (
        f"EXISTS(SELECT 1 FROM texture_categories tc WHERE tc.texture_id={alias}.id "
        "AND tc.confirmation_status='confirmed') OR "
        f"EXISTS(SELECT 1 FROM texture_entity_associations a "
        f"WHERE a.texture_id={alias}.id AND a.confirmation_status='confirmed')"
    )
    suggested = (
        f"EXISTS(SELECT 1 FROM texture_categories tc WHERE tc.texture_id={alias}.id "
        "AND tc.confirmation_status!='confirmed') OR "
        f"EXISTS(SELECT 1 FROM texture_entity_associations a "
        f"WHERE a.texture_id={alias}.id AND a.confirmation_status!='confirmed')"
    )
    partial = (
        f"COALESCE(json_extract({alias}.metadata_json,'$.display_name'),'')!='' "
        f"OR json_array_length({alias}.tags_json)>0"
    )
    return (
        "CASE "
        f"WHEN {authored} OR ({confirmed}) THEN 'Confirmed' "
        f"WHEN {generated} OR ({suggested}) THEN 'Suggested' "
        f"WHEN {partial} THEN 'Partially documented' "
        "ELSE 'Undocumented' END"
    )
