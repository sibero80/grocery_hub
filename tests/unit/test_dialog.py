"""Unit tests for core/dialog.py (UserDialogChannel & MockDialogChannel)."""

from __future__ import annotations

import pytest
from custom_components.grocery_hub.core.dialog import MockDialogChannel, UserDialogChannel
from custom_components.grocery_hub.core.models import Option

pytestmark = pytest.mark.unit


async def test_mock_dialog_channel_protocol_and_idempotency(
    mock_dialog: MockDialogChannel,
) -> None:
    assert isinstance(mock_dialog, UserDialogChannel)

    await mock_dialog.notify("Quote ready", level="info")
    assert mock_dialog.notifications == [("info", "Quote ready")]

    options = [
        Option(id="leave", label="Leave existing cart"),
        Option(id="include", label="Include existing items"),
        Option(id="replace", label="Replace existing cart"),
    ]
    mock_dialog.scripted_answers["cart_policy:q1"] = "include"

    first = await mock_dialog.ask_choice(
        "cart_policy:q1",
        "Cart is not empty. Choose policy:",
        options,
        timeout_s=300,
        default="leave",
    )
    second = await mock_dialog.ask_choice(
        "cart_policy:q1",
        "Cart is not empty. Choose policy:",
        options,
        timeout_s=300,
        default="leave",
    )
    assert first == second
    assert first.value == "include"
    assert first.timed_out is False
    assert len(mock_dialog.asked_questions) == 1


async def test_mock_dialog_timeout_defaults(mock_dialog: MockDialogChannel) -> None:
    options = [
        Option(id="leave", label="Leave"),
        Option(id="replace", label="Replace"),
    ]
    mock_dialog.timed_out_questions.add("cart_policy:timeout")

    ans = await mock_dialog.ask_choice(
        "cart_policy:timeout",
        "Choose policy",
        options,
        timeout_s=60,
        default="leave",
    )
    assert ans.timed_out is True
    assert ans.value == "leave"

    txt = await mock_dialog.ask_text("free_text:1", "Specify brand", timeout_s=60)
    assert txt.timed_out is True
    assert txt.value is None
