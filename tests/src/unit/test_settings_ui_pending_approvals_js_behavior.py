"""Layout, announcements and rendering of the pending-approvals list.

Drives the shipped Settings script through the JSDOM harness. The list element
holds either approval cards or a one-line status message, and the two need
different containers. It is polled while the Tool Security Policies tab is
open, so a poll must neither disturb the cards nor repeat an announcement.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from ha_mcp.settings_ui import render_settings_html

from ._js_harness import _assert_clean_init, run_script
from ._locale_catalogs import catalog_messages
from ._settings_ui_dom import DEFAULT_FETCHES
from ._settings_ui_js_helpers import localized_policy_dom, probe

_MESSAGES = catalog_messages("en")
_EMPTY = _MESSAGES["policies.pending.empty"]
_DISABLED = _MESSAGES["policies.pending.disabled"]
_OFFLINE = _MESSAGES["policies.pending.offline"].replace("{message}", "connection lost")
_ONE_PENDING = _MESSAGES["policies.pending.announcement"].replace("{count}", "1")

_QUEUE_DRAINED = {"status": 200, "json": {"pending": []}}
_QUEUE_DOWN = {"status": 503, "json": {"error": "queue down"}}


def _entry(token: str = "tok-1", **fields: Any) -> dict[str, Any]:
    return {
        "token": token,
        "tool_name": "ha_call_service",
        "args": {"domain": "lock"},
        "expires_at": "2026-11-04T12:00:00Z",
        **fields,
    }


def _queue(*entries: dict[str, Any]) -> dict[str, Any]:
    return {"status": 200, "json": {"pending": list(entries)}}


def _fetches(pending: dict[str, Any], *, enabled: bool = True) -> dict[str, Any]:
    return {
        **DEFAULT_FETCHES,
        "/api/settings/features": {
            "status": 200,
            "json": {
                "flags": {"enable_tool_security_policies": {"value": enabled}},
            },
        },
        "/api/policy/pending": pending,
    }


def _run(settings_script: str, fetches: dict[str, Any], invoke: str) -> Any:
    result = run_script(
        settings_script,
        initial_html=localized_policy_dom("en"),
        fetch_map=fetches,
        invoke=f"""
          const list = document.getElementById('policy-pending-list');
          const region = document.getElementById('policy-pending-announcement');
          await window.policyLoadConfig();
          {invoke}
        """,
    )
    _assert_clean_init(result)
    return result


@pytest.mark.parametrize(
    ("next_response", "expected_text", "expected_role", "expected_live"),
    [
        (_QUEUE_DRAINED, _EMPTY, "status", "polite"),
        (_QUEUE_DOWN, "queue down", "alert", "assertive"),
        ({"throw": "connection lost"}, _OFFLINE, "alert", "assertive"),
    ],
    ids=["queue-drained", "queue-unreachable", "server-offline"],
)
def test_pending_cards_leave_the_centered_empty_state_box(
    settings_script: str,
    next_response: dict,
    expected_text: str,
    expected_role: str,
    expected_live: str,
) -> None:
    """``backup-empty`` is the dashed, centred box for a one-line message.
    Left on the list while cards render, it centres the tool name, the
    argument JSON and the buttons, and draws a second box around them. The
    list is reused for every state, so a message that follows the cards
    has to get the box back, and a failure has to interrupt the reader."""
    result = _run(
        settings_script,
        _fetches({"responses": [_queue(_entry()), next_response]}),
        """
          await window.policyLoadPending();
          list.dataset.classWithCards = list.className;
          list.dataset.cardCount = String(
            list.querySelectorAll('[data-pending-token]').length
          );
          await window.policyLoadPending();
          list.dataset.classAfterCards = list.className;
          list.dataset.textAfterCards = list.textContent;
          list.dataset.roleAfterCards = region.getAttribute('role');
          list.dataset.liveAfterCards = region.getAttribute('aria-live');
        """,
    )

    assert probe(result, "card-count") == "1"
    assert "backup-empty" not in (probe(result, "class-with-cards") or "")
    assert "backup-empty" in (probe(result, "class-after-cards") or "")
    assert expected_text in (probe(result, "text-after-cards") or "")
    assert probe(result, "role-after-cards") == expected_role
    assert probe(result, "live-after-cards") == expected_live


def test_status_changes_are_announced_once_with_failures_assertive(
    settings_script: str,
) -> None:
    """The list is polled and is not itself a live region, so the announcement
    has to be written once per change: rewriting it on every poll would make a
    screen reader repeat an unchanged outage."""
    result = _run(
        settings_script,
        _fetches(
            {
                "responses": [
                    _QUEUE_DOWN,
                    _QUEUE_DOWN,
                    _QUEUE_DRAINED,
                    _queue(_entry()),
                ]
            }
        ),
        """
          let writes = 0;
          const observer = new MutationObserver((records) => { writes += records.length; });
          observer.observe(region, {childList: true, characterData: true, subtree: true});
          await window.policyLoadPending();
          await window.policyLoadPending();
          list.dataset.outageWrites = String(writes);
          list.dataset.outageRole = region.getAttribute('role');
          list.dataset.outageLive = region.getAttribute('aria-live');
          list.dataset.outageText = region.textContent;
          await window.policyLoadPending();
          list.dataset.emptyRole = region.getAttribute('role');
          list.dataset.emptyLive = region.getAttribute('aria-live');
          list.dataset.emptyText = region.textContent;
          await window.policyLoadPending();
          list.dataset.textWithCards = region.textContent;
          observer.disconnect();
        """,
    )

    assert probe(result, "outage-writes") == "1"
    assert probe(result, "outage-role") == "alert"
    assert probe(result, "outage-live") == "assertive"
    assert probe(result, "outage-text") == "queue down"
    assert probe(result, "empty-role") == "status"
    assert probe(result, "empty-live") == "polite"
    assert probe(result, "empty-text") == _EMPTY
    assert probe(result, "text-with-cards") == _ONE_PENDING


def test_pending_list_shows_off_message_when_feature_disabled(
    settings_script: str,
) -> None:
    """When the flag is off, /api/policy/pending 503s. The UI should say the
    feature is just turned off, NOT the misleading "sidecar / unavailable"
    text the earlier code showed. A deliberate setting is no failure, so this
    is the one message that stays in the box without interrupting the reader."""
    result = _run(
        settings_script,
        _fetches(
            {"status": 503, "json": {"error": "irrelevant when flag is off"}},
            enabled=False,
        ),
        """
          await window.policyLoadPending();
          list.dataset.offText = list.textContent;
          list.dataset.offClass = list.className;
          list.dataset.offRegionText = region.textContent;
          list.dataset.offRole = region.getAttribute('role');
          list.dataset.offLive = region.getAttribute('aria-live');
        """,
    )

    assert probe(result, "off-text") == _DISABLED
    assert "backup-empty" in (probe(result, "off-class") or "")
    assert probe(result, "off-region-text") == _DISABLED
    assert probe(result, "off-role") == "status"
    assert probe(result, "off-live") == "polite"


def test_a_poll_of_the_same_queue_keeps_focus_on_the_decision_button(
    settings_script: str,
) -> None:
    """Rebuilding unchanged cards removes the focused Approve or Deny button
    from the DOM and drops focus to ``<body>``, so a keyboard or screen-reader
    user would have only until the next poll to reach and press it."""
    result = _run(
        settings_script,
        _fetches(_queue(_entry())),
        """
          await window.policyLoadPending();
          const button = list.querySelector('[data-policy-action="approve"]');
          button.focus();
          list.dataset.focusBeforePoll = String(document.activeElement === button);
          await window.policyLoadPending();
          list.dataset.focusAfterPoll = String(document.activeElement === button);
        """,
    )

    assert probe(result, "focus-before-poll") == "true"
    assert probe(result, "focus-after-poll") == "true"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (("tok-1",), ("tok-1", "tok-2")),
        (("tok-1", "tok-2"), ("tok-1",)),
    ],
    ids=["another-arrives", "another-is-decided"],
)
def test_queue_change_preserves_the_focused_approval_card(
    settings_script: str, before: tuple[str, ...], after: tuple[str, ...]
) -> None:
    """Adding or removing another approval must not interrupt the current one."""
    result = _run(
        settings_script,
        _fetches(
            {
                "responses": [
                    _queue(*(_entry(token) for token in before)),
                    _queue(*(_entry(token) for token in after)),
                ]
            }
        ),
        """
          await window.policyLoadPending();
          const selector = '[data-pending-token="tok-1"]';
          const original = list.querySelector(selector);
          const button = original.querySelector('[data-policy-action="approve"]');
          button.focus();
          list.dataset.initialFocus = String(document.activeElement === button);

          await window.policyLoadPending();
          list.dataset.retainedCard = String(list.querySelector(selector) === original);
          list.dataset.retainedFocus = String(document.activeElement === button);
          list.dataset.queueOrder = Array.from(
            list.querySelectorAll('[data-pending-token]'), card => card.dataset.pendingToken
          ).join(',');
        """,
    )

    assert probe(result, "initial-focus") == "true"
    assert probe(result, "retained-card") == "true"
    assert probe(result, "retained-focus") == "true"
    assert probe(result, "queue-order") == ",".join(after)


def test_a_replaced_approval_is_announced_though_the_count_is_unchanged(
    settings_script: str,
) -> None:
    """One approval decided and another arriving between two polls leaves the
    count, and so the announcement text, identical. The reader still has to
    hear about the new approval, and only about that."""
    result = _run(
        settings_script,
        _fetches(
            {
                "responses": [
                    _queue(_entry("tok-1")),
                    _queue(_entry("tok-1")),
                    _queue(_entry("tok-2")),
                ]
            }
        ),
        """
          let writes = 0;
          const observer = new MutationObserver((records) => { writes += records.length; });
          observer.observe(region, {childList: true, characterData: true, subtree: true});
          await window.policyLoadPending();
          await window.policyLoadPending();
          list.dataset.writesSameQueue = String(writes);
          await window.policyLoadPending();
          list.dataset.writesNewQueue = String(writes);
          list.dataset.renderedToken =
            list.querySelector('[data-pending-token]').dataset.pendingToken;
          observer.disconnect();
        """,
    )

    assert probe(result, "writes-same-queue") == "1"
    assert probe(result, "writes-new-queue") == "2"
    assert probe(result, "rendered-token") == "tok-2"


def test_a_shortened_deadline_is_shown_and_announced_without_taking_focus(
    settings_script: str,
) -> None:
    """A dynamic-target approval can have its deadline cut after it is queued,
    with the token unchanged. Keeping the old text would promise the person
    deciding more time than the approval has left, and rebuilding the card
    would take the button from under them just as time runs short. With focus
    held on that button, only an announcement tells a screen-reader user."""
    shortened = "2026-11-04T11:01:00Z"
    result = _run(
        settings_script,
        _fetches(
            {
                "responses": [
                    _queue(_entry()),
                    _queue(_entry(expires_at=shortened)),
                ]
            }
        ),
        """
          await window.policyLoadPending();
          const button = list.querySelector('[data-policy-action="deny"]');
          button.focus();
          await window.policyLoadPending();
          list.dataset.shownExpiry =
            list.querySelector('.policy-pending-expires').textContent;
          list.dataset.focusKept = String(document.activeElement === button);
          list.dataset.announcedExpiry = region.textContent;
          list.dataset.expiryLive = region.getAttribute('aria-live');
        """,
    )

    expiry = _MESSAGES["policies.pending.expires"].replace("{time}", shortened)
    assert probe(result, "shown-expiry") == expiry
    assert probe(result, "focus-kept") == "true"
    assert probe(result, "announced-expiry") == f"ha_call_service: {expiry}"
    assert probe(result, "expiry-live") == "polite"


def test_every_shortened_deadline_is_announced(settings_script: str) -> None:
    """Two approvals can share a tool name and be cut to the same deadline, one
    poll apart, so the second announcement has identical text. Cut in one poll,
    both have to be read out rather than one standing in for the other."""
    first_cut = "2026-11-04T11:01:00Z"
    second_cut = "2026-11-04T11:00:30Z"
    result = _run(
        settings_script,
        _fetches(
            {
                "responses": [
                    _queue(_entry("tok-1"), _entry("tok-2")),
                    _queue(_entry("tok-1", expires_at=first_cut), _entry("tok-2")),
                    _queue(
                        _entry("tok-1", expires_at=first_cut),
                        _entry("tok-2", expires_at=first_cut),
                    ),
                    _queue(
                        _entry("tok-1", expires_at=second_cut),
                        _entry("tok-2", expires_at=second_cut),
                    ),
                ]
            }
        ),
        """
          await window.policyLoadPending();
          let writes = 0;
          const observer = new MutationObserver((records) => { writes += records.length; });
          observer.observe(region, {childList: true, characterData: true, subtree: true});
          await window.policyLoadPending();
          await window.policyLoadPending();
          list.dataset.writesForIdenticalText = String(writes);
          await window.policyLoadPending();
          list.dataset.bothAnnounced = region.textContent;
          observer.disconnect();
        """,
    )

    expiry = _MESSAGES["policies.pending.expires"].replace("{time}", second_cut)
    assert probe(result, "writes-for-identical-text") == "2"
    assert (
        probe(result, "both-announced")
        == f"ha_call_service: {expiry} ha_call_service: {expiry}"
    )


def test_cards_return_after_an_outage_with_the_same_queue(
    settings_script: str,
) -> None:
    """An outage replaces the cards with a message while the queue itself may
    not change, so the queue seen before it must not count as already shown."""
    result = _run(
        settings_script,
        _fetches({"responses": [_queue(_entry()), _QUEUE_DOWN, _queue(_entry())]}),
        """
          await window.policyLoadPending();
          await window.policyLoadPending();
          await window.policyLoadPending();
          list.dataset.cardCount = String(
            list.querySelectorAll('[data-pending-token]').length
          );
          list.dataset.classAfterOutage = list.className;
          list.dataset.announcedAfterOutage = region.textContent;
          list.dataset.liveAfterOutage = region.getAttribute('aria-live');
        """,
    )

    assert probe(result, "card-count") == "1"
    assert "backup-empty" not in (probe(result, "class-after-outage") or "")
    assert probe(result, "announced-after-outage") == _ONE_PENDING
    assert probe(result, "live-after-outage") == "polite"


def test_agent_supplied_approval_fields_stay_inert_text(
    settings_script: str,
) -> None:
    """``tool_name``, ``args`` and ``token`` come from the agent's call, so
    markup in them must not run on the page where a human grants approval."""
    token = 'tok"><img src=x onerror="window.pwned=1">'
    result = _run(
        settings_script,
        _fetches(
            _queue(
                _entry(
                    token,
                    tool_name='<img src=x onerror="window.pwned=1">',
                    args={"note": "</pre><script>window.pwned=1</script>"},
                )
            )
        ),
        f"""
          await window.policyLoadPending();
          list.dataset.injected = String(
            list.querySelectorAll('img, script').length
          );
          list.dataset.buttons = String(
            list.querySelectorAll('button[data-policy-token]').length
          );
          list.dataset.tokenIntact = String(
            list.querySelector('[data-pending-token]').dataset.pendingToken
              === {json.dumps(token)}
          );
        """,
    )

    assert probe(result, "injected") == "0"
    assert probe(result, "buttons") == "2"
    assert probe(result, "token-intact") == "true"


def _bulk(key: str, **values: object) -> str:
    message = _MESSAGES[f"policies.pending.{key}"]
    for name, value in values.items():
        message = message.replace("{" + name + "}", str(value))
    return message


# Awaits the decision a click on a bulk button starts, so its outcome can be read.
_CLICK_AND_WAIT = """
  const decideAll = window.policyDecideAll;
  let decided;
  window.policyDecideAll = (action) => (decided = decideAll(action));
  const press = async (action) => {
    document.getElementById('policy-' + action + '-all-btn').click();
    await decided;
  };
"""

_STAMP_TOAST = """
  const toast = document.querySelector('.ha-toast');
  list.dataset.toastText = toast.querySelector('.ha-toast-msg').textContent;
  list.dataset.toastRole = toast.getAttribute('role');
"""


def test_deciding_all_is_offered_only_for_more_than_one_request(
    settings_script: str,
) -> None:
    """With one request its own card buttons already decide it, and with none
    the bar would offer to decide nothing. The count in the label is what the
    click will decide, so it has to follow the cards while the bar shows."""
    result = _run(
        settings_script,
        _fetches(
            {
                "responses": [
                    _queue(_entry("tok-1")),
                    _queue(_entry("tok-1"), _entry("tok-2")),
                    _queue(_entry("tok-1"), _entry("tok-2"), _entry("tok-3")),
                    _QUEUE_DOWN,
                ]
            }
        ),
        """
          const bar = document.getElementById('policy-pending-bulk');
          const labels = () => ['approve', 'deny'].map(
            name => document.getElementById('policy-' + name + '-all-btn').textContent
          ).join('|');
          await window.policyLoadPending();
          list.dataset.hiddenWithOne = String(bar.hidden);
          await window.policyLoadPending();
          list.dataset.hiddenWithTwo = String(bar.hidden);
          list.dataset.labelsWithTwo = labels();
          await window.policyLoadPending();
          list.dataset.labelsWithThree = labels();
          await window.policyLoadPending();
          list.dataset.hiddenAfterOutage = String(bar.hidden);
        """,
    )

    assert probe(result, "hidden-with-one") == "true"
    assert probe(result, "hidden-with-two") == "false"
    for count in (2, 3):
        name = "labels-with-two" if count == 2 else "labels-with-three"
        assert probe(result, name) == "|".join(
            _bulk(key, count=count) for key in ("approve_all", "deny_all")
        )
    assert probe(result, "hidden-after-outage") == "true"


@pytest.mark.parametrize(
    ("action", "outcome"), [("approve", "bulk_approved"), ("deny", "bulk_denied")]
)
def test_deciding_all_sends_the_cards_on_the_page_in_one_request(
    settings_script: str, action: str, outcome: str
) -> None:
    """The tokens sent are the cards the person was looking at: asking the
    server to decide whatever is pending would approve a request that arrived
    after the click. Approving several writes at once is confirmed first, with
    the count and how many calls each tool has. When every card was decided,
    the page says so without raising an alert."""
    tokens = ["tok-1", "tok-2", "tok-3"]
    result = _run(
        settings_script,
        {
            **_fetches(
                {
                    "responses": [
                        _queue(
                            _entry("tok-1"),
                            _entry("tok-2"),
                            _entry("tok-3", tool_name="ha_x"),
                        ),
                        _QUEUE_DRAINED,
                    ]
                }
            ),
            f"/api/policy/{action}": {
                "status": 200,
                "json": {"results": dict.fromkeys(tokens, "applied")},
            },
        },
        f"""
          {_CLICK_AND_WAIT}
          await window.policyLoadPending();
          await press('{action}');
          {_STAMP_TOAST}
        """,
    )

    posts = [f for f in result.fetches if f["method"] == "POST"]
    assert [(post["url"], json.loads(post["body"])) for post in posts] == [
        (f"./api/policy/{action}", {"tokens": tokens})
    ]
    assert result.confirms == (
        [
            _bulk(
                "confirm_approve_all",
                count=3,
                tools="ha_call_service × 2\nha_x × 1",
            )
        ]
        if action == "approve"
        else []
    )
    assert probe(result, "toast-text") == _bulk(outcome, applied=3, count=3)
    assert probe(result, "toast-role") == "status"


def test_declining_the_confirmation_approves_nothing(settings_script: str) -> None:
    result = _run(
        settings_script,
        _fetches(_queue(_entry("tok-1"), _entry("tok-2"))),
        """
          await window.policyLoadPending();
          window.confirm = () => false;
          await window.policyDecideAll('approve');
        """,
    )

    assert [f for f in result.fetches if f["method"] == "POST"] == []


def test_a_second_click_while_deciding_sends_nothing(settings_script: str) -> None:
    """The second request would find every card already decided and replace
    the outcome with a report that none of them was."""
    result = _run(
        settings_script,
        {
            **_fetches(_queue(_entry("tok-1"), _entry("tok-2"))),
            "/api/policy/deny": {
                "status": 200,
                "json": {"results": {"tok-1": "applied", "tok-2": "applied"}},
            },
        },
        """
          await window.policyLoadPending();
          const denyAll = document.getElementById('policy-deny-all-btn');
          denyAll.click();
          denyAll.click();
          document.getElementById('policy-approve-all-btn').click();
        """,
    )

    assert len([f for f in result.fetches if f["method"] == "POST"]) == 1
    assert result.confirms == []


def test_requests_that_were_not_decided_are_named(settings_script: str) -> None:
    """A card can expire or be decided another way between the poll and the
    click. The rest are still decided, and since every card then leaves the
    page, the message is the only place that says which tools' requests were
    not."""
    result = _run(
        settings_script,
        {
            **_fetches(
                {
                    "responses": [
                        _queue(
                            _entry("tok-1"),
                            _entry("tok-2", tool_name="ha_x"),
                            _entry("tok-3", tool_name="ha_x"),
                            _entry("tok-4", tool_name="ha_y"),
                            _entry("tok-5", tool_name="ha_z"),
                        ),
                        _QUEUE_DRAINED,
                    ]
                }
            ),
            "/api/policy/deny": {
                "status": 200,
                "json": {
                    "results": {
                        "tok-1": "applied",
                        "tok-2": "expired",
                        "tok-3": "expired",
                        "tok-4": "already_decided",
                        "tok-5": "unknown_token",
                    }
                },
            },
        },
        f"""
          await window.policyLoadPending();
          await window.policyDecideAll('deny');
          {_STAMP_TOAST}
        """,
    )

    assert probe(result, "toast-text") == " ".join(
        [
            _bulk("bulk_denied", applied=1, count=5),
            _bulk("bulk_expired", tools="ha_x × 2"),
            _bulk("bulk_already_decided", tools="ha_y × 1"),
            _bulk("bulk_unknown_token", tools="ha_z × 1"),
        ]
    )
    assert probe(result, "toast-role") == "alert"


@pytest.mark.parametrize(
    ("reply", "alert"),
    [
        (
            {"status": 400, "json": {"error": "bad batch"}},
            _MESSAGES["policies.pending.action_failed"].replace(
                "{detail}", "bad batch"
            ),
        ),
        (
            {"throw": "connection lost"},
            _MESSAGES["errors.network"].replace("{message}", "connection lost"),
        ),
    ],
    ids=["refused", "never-reached-the-server"],
)
def test_a_batch_that_was_not_decided_says_why_and_can_be_tried_again(
    settings_script: str, reply: dict[str, Any], alert: str
) -> None:
    """Left disabled after a refusal or a dropped connection, the buttons
    would stay dead until the page is reloaded."""
    result = _run(
        settings_script,
        {
            **_fetches(_queue(_entry("tok-1"), _entry("tok-2"))),
            "/api/policy/deny": reply,
        },
        """
          await window.policyLoadPending();
          await window.policyDecideAll('deny');
          list.dataset.stillDisabled = String(
            ['policy-approve-all-btn', 'policy-deny-all-btn'].some(
              id => document.getElementById(id).disabled
            )
          );
        """,
    )

    assert result.alerts == [alert]
    assert probe(result, "still-disabled") == "false"


@pytest.mark.parametrize(
    "decide",
    [
        """
          const button = list.querySelector('[data-policy-action="approve"]');
          button.focus();
          await window.policyDecide('tok-1', 'approve');
        """,
        """
          const button = document.getElementById('policy-deny-all-btn');
          button.focus();
          await window.policyDecideAll('deny');
        """,
    ],
    ids=["one-card", "all-cards"],
)
def test_focus_stays_at_the_list_when_the_pressed_button_leaves_the_page(
    settings_script: str, decide: str
) -> None:
    """A decided card is removed, and the bar hides once fewer than two cards
    remain. A keyboard user whose focus went with the button would be sent
    back to the top of the page."""
    result = _run(
        settings_script,
        {
            **_fetches(
                {
                    "responses": [
                        _queue(_entry("tok-1"), _entry("tok-2")),
                        _QUEUE_DRAINED,
                    ]
                }
            ),
            "/api/policy/approve": {"status": 200, "json": {"approved": True}},
            "/api/policy/deny": {
                "status": 200,
                "json": {"results": {"tok-1": "applied", "tok-2": "applied"}},
            },
        },
        f"""
          await window.policyLoadPending();
          {decide}
          list.dataset.focusAtList = String(document.activeElement === list);
        """,
    )

    assert probe(result, "focus-at-list") == "true"


@pytest.mark.parametrize(
    ("focus", "left"),
    [
        ("document.getElementById('policy-approve-all-btn')", ("tok-1",)),
        ("""list.querySelector('[data-pending-token="tok-2"] button')""", ("tok-1",)),
        ("list.querySelector('[data-policy-action]')", ()),
    ],
    ids=["bar-hides", "its-card-goes", "last-card-goes"],
)
def test_focus_stays_at_the_list_when_a_poll_takes_the_focused_button_away(
    settings_script: str, focus: str, left: tuple[str, ...]
) -> None:
    """A request can expire while focus is on its card, or on the bar it
    shares with one other card. The next poll removes that button, and a
    keyboard user would be sent back to the top of the page."""
    result = _run(
        settings_script,
        _fetches(
            {
                "responses": [
                    _queue(_entry("tok-1"), _entry("tok-2")),
                    _queue(*(_entry(token) for token in left)),
                ]
            }
        ),
        f"""
          await window.policyLoadPending();
          {focus}.focus();
          list.dataset.focusBefore = String(document.activeElement !== document.body);
          await window.policyLoadPending();
          list.dataset.focusAtList = String(document.activeElement === list);
        """,
    )

    assert probe(result, "focus-before") == "true"
    assert probe(result, "focus-at-list") == "true"


def test_focus_the_person_moved_during_a_decision_is_left_alone(
    settings_script: str,
) -> None:
    """The reply takes a moment. Someone who has already moved on to another
    control must not be pulled back to the list when it arrives."""
    result = _run(
        settings_script,
        {
            **_fetches(
                {
                    "responses": [
                        _queue(_entry("tok-1"), _entry("tok-2")),
                        _QUEUE_DRAINED,
                    ]
                }
            ),
            "/api/policy/approve": {"status": 200, "json": {"approved": True}},
        },
        """
          await window.policyLoadPending();
          list.querySelector('[data-policy-action="approve"]').focus();
          const deciding = window.policyDecide('tok-1', 'approve');
          const elsewhere = document.getElementById('policy-wait-seconds');
          elsewhere.focus();
          await deciding;
          list.dataset.focusKept = String(document.activeElement === elsewhere);
        """,
    )

    assert probe(result, "focus-kept") == "true"


def test_the_shipped_bar_shows_only_while_it_has_something_to_decide(
    settings_script: str,
) -> None:
    """The bar shares the flex layout of a card's buttons, and that rule alone
    overrides ``hidden``: two empty buttons would show before the first poll,
    and the bar would stay with one card or none. The JSDOM fixture hand-writes
    its elements, so this takes the bar and the stylesheet from the page a
    browser receives."""
    page = render_settings_html()
    css = re.search(r"<style>(.*?)</style>", page, re.S)
    bar = re.search(r'<div id="policy-pending-bulk".*?</div>', page, re.S)
    assert css is not None
    assert bar is not None
    dom = re.sub(
        r'<div id="policy-pending-bulk".*?</div>',
        lambda _: bar.group(0),
        localized_policy_dom("en"),
        flags=re.S,
    ).replace("</body>", f"<style>{css.group(1)}</style></body>")
    result = run_script(
        settings_script,
        initial_html=dom,
        fetch_map=_fetches(
            {
                "responses": [
                    _queue(_entry("tok-1"), _entry("tok-2")),
                    _queue(_entry("tok-1")),
                ]
            }
        ),
        invoke="""
          const list = document.getElementById('policy-pending-list');
          const display = () =>
            getComputedStyle(document.getElementById('policy-pending-bulk')).display;
          await window.policyLoadConfig();
          list.dataset.displayBeforeAPoll = display();
          await window.policyLoadPending();
          list.dataset.displayWithTwo = display();
          await window.policyLoadPending();
          list.dataset.displayWithOne = display();
        """,
    )
    _assert_clean_init(result)

    assert probe(result, "display-before-a-poll") == "none"
    assert probe(result, "display-with-two") == "flex"
    assert probe(result, "display-with-one") == "none"


def test_page_ships_a_polite_region_and_the_centered_empty_list() -> None:
    """The JSDOM fixture hand-writes these elements, so only this sees the
    markup a browser receives: without the live-region attributes the first
    message is lost, without the hiding class every announcement shows on the
    page, and without its class the empty list starts unstyled."""
    page = render_settings_html()
    region = re.search(r'<div id="policy-pending-announcement"[^>]*>', page)
    empty_list = re.search(r'<div id="policy-pending-list"[^>]*>', page)

    assert region is not None
    assert 'class="visually-hidden"' in region.group(0)
    assert 'role="status"' in region.group(0)
    assert 'aria-live="polite"' in region.group(0)
    assert empty_list is not None
    assert 'class="backup-empty"' in empty_list.group(0)


def test_an_empty_queue_says_when_policies_are_off(settings_script: str) -> None:
    """The server answers with its empty queue while the switch is off, and
    "No pending approvals" would read as if calls were being checked."""
    result = _run(
        settings_script,
        _fetches(_QUEUE_DRAINED, enabled=False),
        "await window.policyLoadPending(); list.dataset.offText = list.textContent;",
    )

    assert probe(result, "off-text") == _DISABLED


@pytest.mark.parametrize("restart_required", [False, True])
def test_only_a_flag_that_needs_a_restart_asks_for_one(
    settings_script: str, restart_required: bool
) -> None:
    fetches = _fetches(_QUEUE_DRAINED)
    fetches["/api/settings/features"] = {
        "byMethod": {
            "GET": fetches["/api/settings/features"],
            "POST": {"status": 200, "json": {"restart_required": restart_required}},
        }
    }
    result = _run(
        settings_script,
        fetches,
        """
          await window.saveFeatureFlag('enable_tool_security_policies', true);
          list.dataset.noticeShown = String(
            document.getElementById('restartNotice').classList.contains('show')
          );
        """,
    )

    assert probe(result, "notice-shown") == str(restart_required).lower()
