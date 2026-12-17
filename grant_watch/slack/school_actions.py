"""Bind Grant's native school email approvals to genuine Slack button messages."""

from __future__ import annotations

import json
from contextlib import closing
from typing import Any

from slack_bolt import Ack, App
from slack_sdk import WebClient

from .. import db, school_edit, school_sequence as sequence
from ..school_prospects import ResearchHold


def register(app: App) -> None:
    """Register both exact-action handlers on the existing Grant Slack app."""

    @app.action("grant_school_approve")
    @app.action("grant_school_stop")
    def school_action(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        """Authorize only the rep bound to the delivered approval card."""
        from . import grant

        ack()
        item = (body.get("actions") or [{}])[0]
        room = str((body.get("channel") or {}).get("id") or "")
        user = str((body.get("user") or {}).get("id") or "")
        ts = str((body.get("container") or {}).get("message_ts") or "")
        if not grant._active_human_channel_member(client, user, room):
            return
        try:
            with closing(db.connect()) as conn:
                reply = sequence.action(
                    conn,
                    str(item.get("value") or ""),
                    grant._workspace_id(body),
                    room,
                    ts,
                    user,
                    item.get("action_id") == "grant_school_stop",
                )
        except ResearchHold as exc:
            reply = str(exc)
        client.chat_postEphemeral(channel=room, user=user, text=reply)

    @app.action("grant_school_edit")
    def edit_email(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        """Show the pending body; recipient, sender, opt-out and signer remain bound."""
        from . import grant

        ack()
        token = body["actions"][0]["value"]
        owner, room, ts = (
            body["user"]["id"],
            body["channel"]["id"],
            body["container"]["message_ts"],
        )
        if not grant._active_human_channel_member(client, owner, room):
            return
        try:
            with closing(db.connect()) as conn:
                row = school_edit.editable(
                    conn, token, owner, room, ts, grant._workspace_id(body)
                )
            value = row["body"].partition("\n\nIf you’d prefer no further emails")[0]
            client.views_open(
                trigger_id=body["trigger_id"],
                view={
                    "type": "modal",
                    "callback_id": "grant_school_revision",
                    "private_metadata": json.dumps([token, room, ts]),
                    "title": {"type": "plain_text", "text": "Edit school email"},
                    "submit": {"type": "plain_text", "text": "Save for review"},
                    "blocks": [
                        {
                            "type": "input",
                            "block_id": "copy",
                            "label": {
                                "type": "plain_text",
                                "text": "Email body (signature and opt-out are added automatically)",
                            },
                            "element": {
                                "type": "plain_text_input",
                                "action_id": "body",
                                "multiline": True,
                                "max_length": 1400,
                                "initial_value": value,
                            },
                        }
                    ],
                },
            )
        except ResearchHold as exc:
            client.chat_postEphemeral(channel=room, user=owner, text=str(exc))

    @app.view("grant_school_revision")
    def save_revision(ack: Ack, body: dict[str, Any], client: WebClient) -> None:
        """Save the owner’s revision for a new preview and separate approval."""
        from . import grant

        token, room, ts = json.loads(body["view"]["private_metadata"])
        owner = body["user"]["id"]
        value = body["view"]["state"]["values"]["copy"]["body"]["value"]
        try:
            if not grant._active_human_channel_member(client, owner, room):
                raise ResearchHold("This action requires channel membership.")
            with closing(db.connect()) as conn:
                school_edit.save(
                    conn, token, owner, room, ts, grant._workspace_id(body), value
                )
        except ResearchHold as exc:
            ack(response_action="errors", errors={"copy": str(exc)})
            return
        ack()
