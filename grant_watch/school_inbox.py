"""Stop on inbound evidence. Only explicit buying interest earns a Slack alert."""

from __future__ import annotations

import re
from dataclasses import dataclass
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr

from bs4 import BeautifulSoup


@dataclass(frozen=True)
class Signal:
    """Only controlled summaries and Gmail identifiers leave the parser."""

    reason: str
    suppress: str = ""
    summary: str = ""
    mailbox: str = ""
    thread: str = ""
    message_id: str = ""
    author: str = ""


_STOP = re.compile(
    r"\b(?:unsubscrib\w*|opt[ -]?out|remove (?:me|us|my email|our email)|"
    r"take (?:me|us) off|delete (?:me|my (?:email|address|information))|stop reaching out|(?:do not|don't|never) (?:send|e-?mail|contact|reach out|call|message)|"
    r"stop (?:sending|emailing|contacting|messaging)|no (?:more|further) (?:contact|emails?|messages?))\b"
    r"|^stop[.!, ]*$"
)
_DECLINE = re.compile(
    r"\b(?:not (?:at all |currently |really |particularly |very |that )?(?:interested|looking|a fit|needed|for us|moving forward)|"
    r"no (?:thanks?|thank you|interest|need|budget|plans?)|pass (?:on|for)|not (?:going to|planning to) (?:buy|purchase|proceed)|not a priority|no longer interested|we(?:'ll| will) pass|decline|"
    r"(?:don't|do not|won't) (?:need|want|have any interest)|already (?:covered|have a vendor|have a provider)|"
    r"not right now|not at this time|not now)\b|^no[.! ]*$"
)
_AUTO = re.compile(
    r"\b(?:out of (?:the )?office|auto(?:matic)?[ -]?(?:reply|response)|on (?:vacation|leave)|away from (?:my|the) office)\b"
)
_QUOTE = re.compile(
    r"^(?:>|on .+wrote:|from:|sent:|[-_]{2,}\s*(?:original|forwarded) message|--$|_{4,}|sent from my )",
    re.I,
)


def _words(mail: EmailMessage) -> str:
    """Read only the authored body, excluding attachments, quoted history and signatures."""
    body = mail.get_body(preferencelist=("plain", "html"))
    if body is None:
        return ""
    text = str(body.get_content())
    if body.get_content_type() == "text/html":
        soup = BeautifulSoup(text, "html.parser")
        for node in soup.select(
            "blockquote,.gmail_quote,.gmail_signature,script,style,[hidden]"
        ):
            node.decompose()
        for node in soup.select("br,p,div"):
            node.insert_before("\n")
        text = soup.get_text(" ")
    lines = []
    for line in text.splitlines():
        if _QUOTE.match(line.strip()):
            break
        lines.append(line)
    return " ".join(" ".join(lines).casefold().replace("’", "'").split())


def _interest(text: str) -> str:
    """Prefer silence for vague replies. Never interpolate untrusted prose into Slack."""
    if re.search(
        r"\b(?:no|not|never|don't|can't|cannot|isn't|aren't|won't|wrong person|maybe later|if interested|at a later date|reach out later|try again later|contact someone else|remove|cancel|delete my)\b",
        text,
    ):
        return ""
    topics = [
        topic
        for pattern, topic in (
            (r"\b(?:cameras?|video surveillance|cctv)\b", "cameras"),
            (r"\b(?:access control|door entry|door security)\b", "access control"),
        )
        if re.search(pattern, text)
    ]
    topic = " and ".join(topics)
    ask = re.search(
        r"\b(?:please|can (?:you|we|i)|could (?:you|we|i)|would you|i'd like|we'd like|we need|i need|let's|interested in)\b",
        text,
    )
    if (
        ask
        or re.search(
            r"\b(?:how much|what (?:is|does|would)|send (?:me |us )?(?:a )?(?:quote|pricing))\b",
            text,
        )
    ) and re.search(
        r"\b(?:pricing|quotes?|estimates?|costs?|prices?|proposal|cost)\b", text
    ):
        return "Asked about pricing" + (f" for {topic}" if topic else "") + "."
    if (
        ask or re.match(r"^(?:call me|reach out|schedule a|happy to|when can we)", text)
    ) and re.search(
        r"\b(?:call|talk(?:ing)?|meet(?:ing)?|discuss(?:ing)?|demo|connect(?:ing)?|chat|speak(?:ing)?)\b",
        text,
    ):
        return "Wants to talk" + (f" about {topic}" if topic else "") + "."
    if re.search(
        r"\b(?:send|share|provide)\b.{0,45}\b(?:information|info|details|brochure|specs)\b",
        text,
    ) and (ask or text.startswith(("send ", "share "))):
        return "Requested more information" + (f" about {topic}" if topic else "") + "."
    if re.search(
        r"^(?:yes[,!.\s]+)?(?:very )?interested(?:[.! ]|$)|\b(?:we are|we're|i am|i'm|we would be|i would be) (?:very )?interested\b",
        text,
    ):
        return f"Interested in {topic}." if topic else "Expressed interest."
    return ""


def classify(
    raw: bytes, domain: str, recipients: list[str], *, linked_thread: bool
) -> Signal | None:
    """Conservatively pause the district even when the evidence cannot justify a ping."""
    mail = message_from_bytes(raw, policy=policy.default)
    sender = parseaddr(str(mail.get("From", "")))[1].casefold()
    host = sender.rpartition("@")[2]
    for part in mail.walk():
        if part.get_content_type() == "message/delivery-status":
            for block in part.get_payload():
                if isinstance(block, str):
                    continue
                final = (
                    str(block.get("Final-Recipient", ""))
                    .rpartition(";")[2]
                    .strip()
                    .lower()
                )
                if final in recipients:
                    if str(block.get("Action", "")).casefold() == "failed" and str(
                        block.get("Status", "")
                    ).startswith("5."):
                        return Signal("Permanent delivery failure.", final)
                    return Signal("Delivery status update.")
    if not (
        linked_thread
        or sender in recipients
        or host == domain
        or host.endswith("." + domain)
    ):
        if any(
            address in raw.decode("utf-8", "replace").lower() for address in recipients
        ):
            return Signal("Possible delivery notice.")
        return None
    text = _words(mail)
    if sender and (linked_thread or sender in recipients) and _STOP.search(text):
        return Signal("Requested no further email.", sender, author=sender)
    if (
        str(mail.get("Auto-Submitted", "no")).casefold() != "no"
        or mail.get("X-Autoreply") is not None
        or mail.get("X-Autorespond") is not None
        or mail.get_content_type() == "multipart/report"
        or sender.startswith(("mailer-daemon@", "postmaster@", "noreply@", "no-reply@"))
        or _AUTO.search(str(mail.get("Subject", "")).casefold() + " " + text)
    ):
        return Signal("Automated response.")
    if "@" not in sender or not (sender in recipients or linked_thread):
        return Signal("Unmatched district correspondence.")
    if _DECLINE.search(text):
        return Signal("Declined outreach.", sender, author=sender)
    summary = _interest(text)
    return Signal(
        "Interested reply." if summary else "Other correspondence.",
        summary=summary,
        author=sender,
    )
