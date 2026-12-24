"""Restore a config subentry from a backup snapshot.

An existing subentry goes through its reconfigure flow, a deleted one through
its create flow; either is filled form by form as an options restore is
(:func:`replay_snapshot`). Home Assistant ends a reconfigure with an abort
whether or not it saved anything, so the caller's readback decides.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from .config_entry_flow import (
    OptionsFlowError,
    _created_subentry_id,
    _OptionsFlowProgress,
    _reject_redaction_sentinels,
    _subentry_ids,
    replay_snapshot,
    subentry_create_lock,
)
from .config_entry_flow_introspect import _FlowType, abort_failed_flow

logger = logging.getLogger(__name__)


class SubentryRecreationError(OptionsFlowError):
    """A failed create; ``subentry_id`` is the subentry it added all the same."""

    subentry_id: str | None = None


@dataclass
class _SubentryFlowProgress(_OptionsFlowProgress):
    """Track a subentry flow; a reconfigure ends in an abort either way."""

    reconfigures: bool = False
    operation = "Subentry restore"

    def record_reply(self, result: dict[str, Any]) -> None:
        if self.reconfigures and result.get("type") == _FlowType.ABORT:
            self.current_step = result
            self.apply_status = "unknown"
            return
        super().record_reply(result)

    async def submit(
        self, client: Any, flow_id: str, payload: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        return await super().submit(
            client, flow_id, payload, submit_fn=client.submit_config_subentry_flow_step
        )


class _RecreationProgress(_SubentryFlowProgress):
    error_type = SubentryRecreationError


def _feed_title_as_name(
    progress: _SubentryFlowProgress, step: dict[str, Any], title: str | None
) -> None:
    """Offer the snapshot's title to a form that asks for a ``name``.

    Many subentry flows (Kitchen Sink's entity, the conversation agents) pop
    the form's ``name`` into the subentry title, so the snapshot's data never
    holds it; without this a form would refuse a required one.
    """
    schema = step.get("data_schema")
    declared = (
        {f.get("name") for f in schema if isinstance(f, dict)}
        if isinstance(schema, list)
        else set()
    )
    if isinstance(title, str) and "name" in declared and "name" not in progress.config:
        progress.config["name"] = title


async def _walk_snapshot(
    client: Any,
    progress: _SubentryFlowProgress,
    subentry_type: str,
    subentry_id: str | None,
    title: str | None = None,
) -> None:
    try:
        _reject_redaction_sentinels(progress.config)
        initial_step = await client.start_config_subentry_flow(
            progress.entry_id, subentry_type, subentry_id=subentry_id
        )
        progress.flow_id = initial_step.get("flow_id")
        progress.start(initial_step)
        _feed_title_as_name(progress, initial_step, title)
        result = await replay_snapshot(client, progress, initial_step)
        if progress.reconfigures:
            if result.get("type") != _FlowType.ABORT:
                raise progress.failure()
        elif (
            result.get("type") != _FlowType.CREATE_ENTRY
            or progress.apply_status != "applied"
        ):
            raise progress.failure()
    except (Exception, asyncio.CancelledError) as err:
        failure = err if isinstance(err, OptionsFlowError) else progress.failure()
        if failure.flow_id and failure.apply_status == "not_applied":
            await abort_failed_flow(
                client.abort_config_subentry_flow,
                failure.flow_id,
                kind="config subentry flow",
            )
        if isinstance(err, (OptionsFlowError, asyncio.CancelledError)):
            raise
        raise failure from err


async def restore_config_subentry(
    client: Any,
    entry_id: str,
    subentry_id: str,
    subentry_type: str,
    data: dict[str, Any],
    stored: dict[str, Any],
    title: str | None = None,
) -> dict[str, Any]:
    """Reconfigure the subentry to ``data``; ``stored`` is its current data.
    ``flow_end`` in the result is Core's abort that ended the flow.

    A snapshot field none of the reconfigure forms offers must still equal the
    stored value. When Home Assistant marks the last form (``last_step``) that
    is checked before anything is submitted; a flow that marks none (most
    subentry flows) is applied and verified by readback.
    Raises :class:`OptionsFlowError` with apply knowledge on failure.
    """
    progress = _SubentryFlowProgress(
        entry_id, config=dict(data), fixed=stored, reconfigures=True
    )
    await _walk_snapshot(client, progress, subentry_type, subentry_id, title)
    ended = progress.current_step
    return {
        "success": True,
        "entry_id": entry_id,
        "subentry_id": subentry_id,
        # Core ends a reconfigure with an abort either way: whether it applied
        # is not known until the readback.
        "apply_status": progress.apply_status,
        # Core's abort, which a mismatched readback is explained by.
        "flow_end": {
            key: ended[key]
            for key in ("reason", "description", "description_placeholders")
            if ended.get(key) is not None
        },
    }


async def _aborted_unfinished(client: Any, flow_id: str) -> bool:
    """Whether a failed create's flow was still open, and is now aborted. Core
    adds the subentry as it closes the flow, never for an aborted one."""
    try:
        await client.abort_config_subentry_flow(flow_id)
    except Exception:
        logger.debug("Flow %s was not aborted", flow_id, exc_info=True)
        return False
    return True


async def recreate_config_subentry(
    client: Any,
    entry_id: str,
    subentry_type: str,
    data: dict[str, Any],
    title: str | None = None,
) -> dict[str, Any]:
    """Create a deleted subentry again from its data; a field no form takes is
    refused before a form Home Assistant marks as last."""
    progress = _RecreationProgress(entry_id, config=dict(data), fixed={})
    async with subentry_create_lock(entry_id):
        before = await _subentry_ids(client, entry_id)
        if before is None:
            # Without the listing the new subentry could not be identified.
            raise progress.failure()
        try:
            await _walk_snapshot(client, progress, subentry_type, None, title)
        except SubentryRecreationError as err:
            if (
                err.apply_status == "unknown"
                and err.flow_id
                and await _aborted_unfinished(client, err.flow_id)
            ):
                progress.apply_status = "not_applied"
                raise progress.failure() from err
            if err.apply_status != "not_applied":
                # Under the lock, so not another create's subentry.
                err.subentry_id = await _created_subentry_id(client, entry_id, before)
            raise
        subentry_id = await _created_subentry_id(client, entry_id, before)
    if subentry_id is None:
        raise SubentryRecreationError(
            "Subentry recreation returned no new identity",
            apply_status="applied",
            entry_id=entry_id,
            flow_id=progress.flow_id,
        )
    return {
        "success": True,
        "entry_id": entry_id,
        "subentry_id": subentry_id,
        "restore_mode": "recreated",
    }
