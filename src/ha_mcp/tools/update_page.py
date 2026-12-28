"""The Updates page as ``ha_manage_updates`` lists it and installs from it:
the lists and groups the component ran from the installed frontend
(``update_entities.read_updates_page``)."""

from typing import Any


def available_ids(page: dict[str, Any]) -> set[str]:
    """The updates the page lists as available: its groups' and its
    not-installable ones."""
    return {
        *(eid for group in page["groups"] for eid in group["entity_ids"]),
        *page["not_installable"],
    }


def page_listing(
    rows: list[dict[str, Any]], page: dict[str, Any], include_skipped: bool
) -> dict[str, Any]:
    """The ``list`` result: the rows the page shows, with its groups; the
    skipped ones only with ``include_skipped``, as the page's "Show skipped"
    does. The order within a list is not the browser's: the page sorts with
    the browser's ``Intl.Collator``, which the component's engine lacks, so
    the frontend's own fallback compare runs."""
    by_id = {row["entity_id"]: row for row in rows}
    grouped = [eid for group in page["groups"] for eid in group["entity_ids"]]
    unavailable = page["not_installable"]
    skipped = [
        *page["skipped"],
        *(e for e in page["not_installable_with_skipped"] if e not in unavailable),
    ]
    shown = [*grouped, *unavailable, *(skipped if include_skipped else [])]
    return {
        "success": True,
        "updates_available": len(available_ids(page)),
        "skipped_count": len(skipped),
        "updates": [by_id[eid] for eid in dict.fromkeys(shown) if eid in by_id],
        "groups": [
            {
                "key": group["key"],
                "title": group.get("title"),
                "show_update_button": group.get("show_update_button"),
                "entity_ids": group["entity_ids"],
            }
            for group in page["groups"]
        ],
        "not_installable": unavailable,
        "include_skipped": include_skipped,
    }


def group_targets(
    rows: list[dict[str, Any]], page: dict[str, Any], keys: list[str]
) -> list[dict[str, Any]]:
    """The rows of the page's groups ``keys`` that an update button installs:
    the ones not installing already. A key the page has no group for has
    nothing pending."""
    groups = {group["key"]: group for group in page["groups"]}
    chosen = [groups[key] for key in keys if key in groups]
    by_id = {row["entity_id"]: row for row in rows}
    return [
        by_id[eid]
        for eid in dict.fromkeys(e for g in chosen for e in g["button_installs"])
        if eid in by_id
    ]


def button_ids(page: dict[str, Any], keys: list[str]) -> set[str]:
    """The updates of the groups ``keys`` that the page shows an update button
    for; the others are installed from their update dialog."""
    return {
        entity_id
        for group in page["groups"]
        if group["key"] in keys and group.get("show_update_button")
        for entity_id in group["button_installs"]
    }


def group_report(page: dict[str, Any], keys: list[str]) -> dict[str, list[str]]:
    """What a group install reports beside its results: the keys of the page's
    groups, the asked keys the page has no group for, and the updates of the
    asked groups their button does not install (the ones installing already)."""
    groups = {group["key"]: group for group in page["groups"]}
    report = {"page_groups": list(groups)}
    if unlisted := [key for key in keys if key not in groups]:
        report["groups_not_on_page"] = unlisted
    if left := [
        entity_id
        for key in keys
        if key in groups
        for entity_id in groups[key]["entity_ids"]
        if entity_id not in groups[key]["button_installs"]
    ]:
        report["not_installed_by_button"] = left
    return report
