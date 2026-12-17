"""Block Kit presentation tests: truth, safety, limits, links, and actions."""

from __future__ import annotations

from dataclasses import replace

from grant_watch.campaign import card
from grant_watch.campaign.routing import Route, RoutingReason
from grant_watch.campaign.snapshot import FrozenSnapshot
from tests.test_rich_snapshot import _draft


def _snapshot(**changes: object) -> FrozenSnapshot:
    """Create one frozen fixture without a database."""
    draft = replace(_draft(), **changes)  # type: ignore[arg-type]
    draft = replace(draft, fallback_text=card.fallback_text(draft))
    return FrozenSnapshot("a" * 32, 1, "2026-07-22T18:00:00+00:00", draft)


def test_gold_card_has_accessible_truthful_sections_and_actions() -> None:
    """The full card labels award, spend window, evidence links, and safe actions."""
    rendered = card.render(_snapshot())
    encoded = str(rendered.blocks)
    assert rendered.text.startswith("GOLD:")
    assert "$500,000 SVPP funding award" in rendered.text
    assert "Spend window" in rendered.text
    assert "Ask Persequor to draft" in encoded
    # The "Not relevant" button was removed 2026-08-06 (Chase: the card is information,
    # not a control surface). It had also never worked in production.
    assert "Not relevant" not in encoded
    assert "Award record" in encoded
    assert "Official website" in encoded
    assert "Contact evidence" in encoded
    assert "Open Salesforce" in encoded
    assert "Send email" not in encoded
    assert "Anybody want to talk?" not in encoded
    assert "remaining" not in encoded.lower()


def test_research_needed_card_offers_no_active_draft_action() -> None:
    """An ambiguous-CRM research card must NOT render the Persequor draft button, must
    show the ambiguity banner, and must claim no relationship/net-new (Chase 2026-07-23)."""
    rendered = card.render(
        _snapshot(
            card_mode="research_needed",
            sf_lookup_status="ambiguous",
            official_website_provenance="verified_org_page",
            sf_display_text="Possible Salesforce matches—review before outreach.",
            route=Route(RoutingReason.TERRITORY, "U01DFJWQQJ3"),
        )
    )
    encoded = str(rendered.blocks)
    assert "Ask Persequor to draft" not in encoded
    assert "Not relevant" not in encoded
    # With no draft button and no "Not relevant" button, a research card has NOTHING to
    # put in an actions block. Slack rejects the whole message for an actions block with
    # an empty `elements` list, so the block must be omitted entirely, not emitted empty.
    assert not [block for block in rendered.blocks if block["type"] == "actions"]
    assert "confirm before outreach" in encoded
    assert "Salesforce match is ambiguous" in encoded
    assert "Website not exact-matched" in encoded  # heuristic website reason
    assert "Possible Salesforce matches—review before outreach" in rendered.text
    assert "territory owner" in encoded  # never "relationship owner"
    assert "relationship owner" not in encoded
    assert "net-new" not in rendered.text.lower()
    assert "confirm before outreach" in rendered.text


def test_draft_ready_salesforce_line_has_no_double_period() -> None:
    """The Salesforce fallback line renders exactly one period, never '…present..'."""
    rendered = card.render(
        _snapshot(sf_display_text="Exact Account match. Open Opportunity present.")
    )
    assert "present.." not in rendered.text
    assert "Exact Account match. Open Opportunity present." in rendered.text


def test_platinum_and_unassigned_routes_render_honestly() -> None:
    """An unmapped state tags nobody and says nothing about it (Chase 2026-08-05:
    the card simply has no routing line — never a guessed owner, never an
    'unassigned territory' label)."""
    rendered = card.render(
        _snapshot(tier="platinum", route=Route(RoutingReason.UNASSIGNED))
    )
    assert "PLATINUM" in str(rendered.blocks)
    assert "Unassigned" not in rendered.text
    assert "Unassigned" not in str(rendered.blocks)
    assert "<@" not in rendered.text
    assert "&lt;@" not in str(rendered.blocks)


def test_verified_route_preserves_only_the_safe_slack_mention() -> None:
    """A roster/membership-validated Slack id remains a functional mention."""
    rendered = card.render(_snapshot())
    assert "<@U01DFJWQQJ3>" in rendered.blocks[1]["text"]["text"]


def test_untrusted_markup_is_neutralized_and_action_values_are_opaque() -> None:
    """Source text cannot inject mentions/links and action values contain no PII.

    The entity name is humanized by `display_entity_name` before escaping, and that
    helper STRIPS `<>*_~|@\\`` rather than escaping them -- so hostile markup vanishes
    outright instead of surviving as visible entities. This asserts the PROPERTY (no
    mention, no link, no injectable fragment reaches the card) rather than the escaping
    mechanism, which changed on 2026-08-06 when the card started humanizing names.
    """
    rendered = card.render(
        _snapshot(entity_name="<!channel> <https://evil.test|click> @here *b* `c`")
    )
    encoded = str(rendered.blocks)
    for injected in (
        "<!channel>",
        "<!here>",
        "@here",
        "<https://evil.test|click>",
        "|click",
        "evil.test",
    ):
        assert injected not in encoded, f"{injected!r} survived into the card"
    assert "&" not in rendered.text.replace("&amp;", ""), "a bare & reached mrkdwn"

    # A draft-ready card still carries exactly one button, whose value is the opaque
    # snapshot id and never PII.
    ready = card.render(_snapshot(card_mode="draft_ready"))
    actions = [b for b in ready.blocks if b["type"] == "actions"][0]["elements"]
    assert {button["value"] for button in actions} == {"a" * 32}
    assert "@" not in actions[0]["value"]
    assert "http" not in actions[0]["value"]


def test_unsafe_links_are_omitted() -> None:
    """Credentials, secrets, non-HTTPS links, and Slack markup never become links."""
    rendered = card.render(
        _snapshot(
            official_website="http://district.test",
            contact_evidence_url="https://user:pass@district.test/staff",
            sf_open_link="https://sf.test/x?access_token=secret",
            award_url="https://award.test/x|<bad>",
        )
    )
    assert not any(block["type"] == "context" for block in rendered.blocks)


def test_block_and_fallback_lengths_are_bounded() -> None:
    """Extremely long source fields stay inside Slack's documented limits."""
    rendered = card.render(
        _snapshot(
            entity_name="X" * 10000,
            contact_name="Y" * 10000,
            sf_display_text="Z" * 10000,
            fallback_text="F" * 10000,
        )
    )
    assert len(rendered.text) <= card.MAX_FALLBACK
    for block in rendered.blocks:
        if "text" in block and isinstance(block["text"], dict):
            assert len(block["text"]["text"]) <= card.MAX_SECTION


def test_salesforce_section_and_link_are_absent_without_evidence() -> None:
    """A complete CRM no-match card does not imply a relationship or show a CRM URL."""
    rendered = card.render(
        _snapshot(
            sf_display_text="", sf_open_link="", sf_lookup_status="complete_no_match"
        )
    )
    encoded = str(rendered.blocks)
    assert "*Salesforce*" not in encoded
    assert "Open Salesforce" not in encoded


def test_month_precision_never_invents_the_first_day() -> None:
    """Month-only evidence renders as a month, never a normalized exact day."""
    rendered = card.render(
        _snapshot(award_date="2026-06-01", award_date_precision="month")
    )
    assert "Federal funds obligated: June 2026" in rendered.text
    assert "June 1, 2026" not in rendered.text
    assert "June 1, 2026" not in str(rendered.blocks)


def test_event_date_label_distinguishes_obligation_from_announcement() -> None:
    """The card labels the exact frozen event semantics: an obligation is 'Federal funds
    obligated' and an announcement is 'Award announced' — never a bare 'Awarded'."""
    obligated = card.render(_snapshot(event_type="award_obligated"))
    announced = card.render(_snapshot(event_type="award_announced"))
    assert "Federal funds obligated" in str(obligated.blocks)
    assert "Federal funds obligated:" in obligated.text
    assert "Awarded" not in obligated.text
    assert "Award announced" in str(announced.blocks)
    assert "Award announced:" in announced.text


def test_context_link_element_respects_aggregate_limit() -> None:
    """Several individually safe long URLs cannot overflow one context element."""
    long_path = "x" * 1900
    rendered = card.render(
        _snapshot(
            official_website=f"https://district.test/{long_path}",
            contact_evidence_url=f"https://district.test/staff/{long_path}",
            sf_open_link=f"https://sf.test/{long_path}",
            award_url=f"https://award.test/{long_path}",
        )
    )
    contexts = [block for block in rendered.blocks if block["type"] == "context"]
    assert contexts
    assert len(contexts[0]["elements"][0]["text"]) <= card.MAX_CONTEXT


def test_untitled_contact_renders_no_dangling_comma() -> None:
    """A verified contact without a job title must not render "Name, — email".

    contact_evidence routinely verifies a named person whose title is absent (prod
    lead #1603, Hoxie School District No 46, 2026-08-06). The comma belongs to the
    title, so it may only appear when a title does. This text IS the notification and
    screen-reader surface, so a broken line here is what a rep reads on their phone.
    """
    untitled = card.render(_snapshot(contact_title=""))
    assert ", —" not in untitled.text
    assert "Contact: Jon Smith — jon@montebello.k12.ca.us." in untitled.text

    titled = card.render(_snapshot(contact_title="IT Director"))
    assert "Contact: Jon Smith, IT Director — jon@montebello.k12.ca.us." in titled.text


def test_native_school_research_with_ambiguous_crm() -> None:
    """A native school card can research exact NCES evidence through the customer-domain list."""
    rendered = card.render(
        _snapshot(
            audience="C0BSDPM2KPB",
            card_mode="research_needed",
            sf_lookup_status="ambiguous",
            official_website_provenance="nces",
        )
    )
    assert "Prepare Grant school outreach" in str(rendered.blocks)
    assert "confirm before outreach" not in rendered.text
