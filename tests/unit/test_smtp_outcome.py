"""Sent, refused or unknown: what a send says is what the server answered to the message.

An e-mail that was accepted and is reported as failed goes out twice, once for each attempt of a
caller that retries. So the closing of the session never changes the outcome, and a connection lost
between the message and its answer has a name of its own.

The real ``_SMTP`` runs here, over a relay in memory that stands where its socket would be.
"""

from __future__ import annotations

import logging
import random
import smtplib
from collections import Counter, deque

import pytest

from cogno_herald import smtp
from cogno_herald.smtp import send_email_with_ics, send_html_email, send_plain_email

CONFIG = {"host": "relay.example.test", "port": 587, "from_email": "from@example.com",
          "use_tls": False}
ANA, RUI = "ana@example.com", "rui@example.com"
SAID = "the-relay-wrote-this"           # in every text of the relay and of a broken socket

HANGS_UP = b""
RESET = ConnectionResetError(104, SAID)
SILENT = TimeoutError(SAID)
TOO_LONG = b"250 " + b"x" * 9000 + b"\r\n"


class Relay:
    """An SMTP server, as the socket and the file that ``smtplib`` holds.

    ``answers`` replaces what it says at a step (``rcpt`` takes one answer per recipient): bytes are the
    reply, none at all is a closed connection, and an exception is what reading the reply raises. The
    steps in ``deaf`` fail before that, when the client writes.
    """

    def __init__(self, deaf: "tuple[str, ...]" = (), **answers):
        self.answers = {"ehlo": b"250 hello\r\n", "mail": b"250 ok\r\n", "rcpt": [b"250 ok\r\n"] * 2,
                        "data": b"354 go ahead\r\n", "message": b"250 queued\r\n",
                        "rset": b"250 ok\r\n", "quit": b"221 bye\r\n", **answers}
        self.answers["rcpt"] = deque(self.answers["rcpt"])
        self.deaf = deaf
        self.heard: "list[str]" = []
        self.reply = b"220 relay.example.test\r\n"

    def sendall(self, data: bytes) -> None:
        step = "message" if self.heard[-1:] == ["data"] and self.reply[:3] == b"354" else (
            data.split()[0].decode().lower())
        self.heard.append(step)
        if step in self.deaf:
            raise BrokenPipeError(32, SAID)
        said = self.answers[step]
        self.reply = said.popleft() if step == "rcpt" else said

    def readline(self, limit: int) -> bytes:
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply[:limit]

    def makefile(self, mode: str) -> "Relay":
        return self

    def settimeout(self, timeout: float) -> None: ...
    def close(self) -> None: ...


@pytest.fixture
def relay(monkeypatch, caplog):
    def _install(*args, **answers) -> Relay:
        server = Relay(*args, **answers)
        monkeypatch.setattr(smtp.socket, "create_connection", lambda *a: server)
        monkeypatch.setattr(smtp.socket, "getfqdn", lambda name="": "sender.example")   # no DNS here
        return server
    caplog.set_level(logging.DEBUG)
    return _install


def _lines(caplog) -> "list[str]":
    assert not any(SAID in repr(vars(record)) for record in caplog.records)
    return [record.getMessage().removeprefix("stage=email ") for record in caplog.records
            if record.name == "cogno_herald.smtp"]


SENDS = {
    "plain": lambda to: send_plain_email(CONFIG, to, "S", "body"),
    "html": lambda to: send_html_email(CONFIG, to, "S", "body", "<p>body</p>"),
    "ics": lambda to: send_email_with_ics(CONFIG, to, "S", "body", "BEGIN:VCALENDAR\r\n"),
}


# ── accepted: nothing that happens afterwards takes it back ───────────────────────────────────

@pytest.mark.parametrize("kind", SENDS)
@pytest.mark.parametrize("closing, noted", [
    ({}, None),
    ({"quit": b"421 " + SAID.encode() + b"\r\n"}, None),          # an answer, whatever it says
    ({"quit": RESET}, "SMTPServerDisconnected"),
    ({"quit": SILENT}, "SMTPServerDisconnected"),
    ({"quit": HANGS_UP}, "SMTPServerDisconnected"),
    ({"quit": TOO_LONG}, "SMTPResponseException"),
    ({"deaf": ("quit",)}, "SMTPServerDisconnected"),
], ids=["ok", "421", "reset", "silent", "dropped", "unreadable", "write-fails"])
async def test_an_accepted_message_is_sent_however_the_session_ends(kind, closing, noted, relay, caplog):
    server = relay(**closing)
    assert await SENDS[kind]([ANA, RUI]) == {"sent": True, "recipients": [ANA, RUI]}
    assert server.heard == ["ehlo", "mail", "rcpt", "rcpt", "data", "message", "quit"]
    note = [f"event=smtp_close_failed error={noted}"] if noted else []
    assert _lines(caplog) == [*note, f"event=sent recipients=2 kind={kind}"]


async def test_no_kind_of_failure_to_close_takes_an_accepted_message_back(monkeypatch, relay):
    relay()

    def breaks(self):
        raise ValueError(SAID)                  # not one of the errors a socket raises

    monkeypatch.setattr(smtp._SMTP, "quit", breaks)
    assert (await SENDS["plain"]([ANA]))["sent"] is True


@pytest.mark.parametrize("answer", [b"200 ok\r\n", b"251 will forward\r\n", b"299 ok\r\n"])
async def test_every_2yz_answer_to_the_message_is_an_acceptance(answer, relay):
    relay(message=answer)
    assert await SENDS["plain"]([ANA]) == {"sent": True, "recipients": [ANA]}


async def test_a_refused_recipient_is_not_among_the_sent(relay, caplog):
    relay(rcpt=[b"550 " + SAID.encode() + b"\r\n", b"250 ok\r\n"])
    assert await SENDS["plain"]([ANA, RUI]) == {"sent": True, "recipients": [RUI]}
    assert _lines(caplog) == ["event=sent recipients=1 kind=plain"]


@pytest.mark.parametrize("answer", [b"200 ok\r\n", b"251 will forward\r\n", b"252 cannot verify\r\n",
                                    b"299 ok\r\n"])
async def test_every_2yz_answer_to_a_recipient_is_an_acceptance(answer, relay):
    relay(rcpt=[answer, b"250 ok\r\n"])
    assert await SENDS["plain"]([ANA, RUI]) == {"sent": True, "recipients": [ANA, RUI]}
    relay(rcpt=[answer])
    assert await SENDS["plain"]([ANA]) == {"sent": True, "recipients": [ANA]}


@pytest.mark.parametrize("kind", SENDS)
async def test_an_address_given_twice_is_written_to_once(kind, relay):
    server = relay(rcpt=[b"250 ok\r\n", b"250 ok\r\n", b"550 no\r\n"])
    assert await SENDS[kind]([RUI, ANA, f" {RUI} "]) == {"sent": True, "recipients": [RUI, ANA]}
    assert server.heard.count("rcpt") == 2


async def test_an_address_given_twice_and_refused_is_not_sent(relay):
    server = relay(rcpt=[b"550 no\r\n"] * 2)
    result = await SENDS["plain"]([ANA, ANA])
    assert (result["sent"], result["error_class"]) == (False, "SMTPRecipientsRefused")
    assert "data" not in server.heard


# ── refused, or lost before the message was handed over: never sent, and safe to try again ────

@pytest.mark.parametrize("closing", [{}, {"quit": RESET}, {"quit": HANGS_UP}],
                         ids=["ok", "reset", "dropped"])
@pytest.mark.parametrize("answers, said", [
    ({"mail": b"550 no\r\n"}, "SMTPSenderRefused code=550"),
    ({"mail": b"421 closing\r\n"}, "SMTPSenderRefused code=421"),
    ({"rcpt": [b"550 no\r\n"] * 2}, "SMTPRecipientsRefused"),
    ({"rcpt": [b"250 ok\r\n", b"421 closing\r\n"]}, "SMTPRecipientsRefused"),
    ({"data": b"554 no\r\n"}, "SMTPDataError code=554"),
    ({"data": b"421 closing\r\n"}, "SMTPDataError code=421"),
    ({"data": b"250 ok\r\n"}, "SMTPDataError code=250"),           # it never asked for the message
    ({"message": b"400 no\r\n"}, "SMTPDataError code=400"),
    ({"message": b"421 closing\r\n"}, "SMTPDataError code=421"),
    ({"message": b"554 no\r\n"}, "SMTPDataError code=554"),
    ({"message": b"599 no\r\n"}, "SMTPDataError code=599"),
    ({"mail": RESET}, "SMTPServerDisconnected"),
    ({"rcpt": [HANGS_UP]}, "SMTPServerDisconnected"),
    ({"data": SILENT}, "SMTPServerDisconnected"),
    ({"deaf": ("data",)}, "SMTPServerDisconnected"),
    # A 354 that answers a recipient asks for no message, and there was none when the connection fell.
    ({"rcpt": [b"250 ok\r\n", b"354 go ahead\r\n"], "data": HANGS_UP}, "SMTPServerDisconnected"),
    ({"rcpt": [b"250 ok\r\n", b"354 go ahead\r\n"], "deaf": ("data",)}, "SMTPServerDisconnected"),
])
async def test_a_message_the_server_did_not_take_keeps_its_reason(answers, said, closing, relay, caplog):
    relay(**answers, **closing)
    result = await SENDS["plain"]([ANA, RUI])
    assert result["sent"] is False and "recipients" not in result
    assert result["error_class"] == said
    assert _lines(caplog)[-1] == f"event=send_failed kind=plain error={said.split()[0]}"


# ── the answer to the message was never read: nobody knows ────────────────────────────────────

@pytest.mark.parametrize("kind", SENDS)
@pytest.mark.parametrize("answers", [
    {"message": HANGS_UP}, {"message": RESET}, {"message": SILENT}, {"message": TOO_LONG},
    {"message": b"hello\r\n"}, {"message": b"354 go ahead\r\n"}, {"message": b"199 ok\r\n"},
    {"message": b"300 ok\r\n"}, {"message": b"399 ok\r\n"}, {"message": b"600 ok\r\n"},
    {"deaf": ("message",)},
], ids=["dropped", "reset", "silent", "unreadable", "no-code", "354", "199", "300", "399", "600",
        "write-fails"])
async def test_a_message_without_an_answer_is_neither_sent_nor_refused(kind, answers, relay, caplog):
    server = relay(**answers)
    assert await SENDS[kind]([ANA]) == {
        "sent": False, "error": "no answer to the message", "error_class": "outcome_unknown"}
    assert server.heard.count("message") == 1
    assert _lines(caplog)[-1] == f"event=send_failed kind={kind} error=_OutcomeUnknown"


def test_a_session_that_had_an_answer_forgets_that_it_was_waiting_for_one(relay):
    """A second message on the same connection, lost before it was handed over, is not unknown."""
    server = relay()
    client = smtp._dial("relay.example.test", 587, connect_timeout=1.0)
    client.sendmail(ANA, [ANA], b"first")
    server.answers["data"] = RESET
    with pytest.raises(smtplib.SMTPServerDisconnected):
        client.sendmail(ANA, [ANA], b"second")


# ── the three words together, over dialogues nobody chose ─────────────────────────────────────

OK, FORWARD, UNVERIFIED = b"250 ok\r\n", b"251 will forward\r\n", b"252 cannot verify\r\n"
GO, LATER, NO, CLOSING = b"354 go\r\n", b"450 later\r\n", b"550 no\r\n", b"421 closing\r\n"
BROKEN = [HANGS_UP, RESET, SILENT, TOO_LONG]
AT_A_STEP = {
    "mail": [OK] * 30 + [GO, NO, CLOSING, HANGS_UP],
    "rcpt": [OK] * 9 + [FORWARD, UNVERIFIED, UNVERIFIED, GO, GO, LATER, NO, NO, CLOSING, HANGS_UP, RESET],
    "data": [GO] * 16 + [OK, NO, CLOSING, *BROKEN],
    "message": [OK] * 3 + [FORWARD, UNVERIFIED, LATER, NO, NO, CLOSING, GO, b"199 ok\r\n", b"hello\r\n", *BROKEN],
    "rset": [OK, NO, HANGS_UP],
    "quit": [b"221 bye\r\n", CLOSING, *BROKEN],
}
SENT_TO = [[ANA], [ANA, RUI], [ANA, ANA], [ANA, RUI, ANA], [f" {ANA}", RUI, ANA, RUI]]


class Witness(Relay):
    """A relay that keeps, for itself, whom it accepted and what it said to the message."""

    def __init__(self, *args, **answers):
        super().__init__(*args, **answers)
        self.accepted: "list[str]" = []
        self.message = "never handed over"

    def sendall(self, data: bytes) -> None:
        heard = len(self.heard)
        try:
            super().sendall(data)
            said = "" if isinstance(self.reply, Exception) or self.reply == TOO_LONG else (
                self.reply[:1].decode())
        except BrokenPipeError:
            said = ""
            raise
        finally:
            if self.heard[heard] == "message":
                self.message = {"2": "accepted", "4": "refused", "5": "refused"}.get(said, "unanswered")
            elif self.heard[heard] == "rcpt" and said == "2":
                address = data.decode().split("<")[1].split(">")[0]
                self.accepted += [address] if address not in self.accepted else []


def _dialogue(rng: random.Random) -> "tuple[list[str], tuple[str, ...], dict]":
    answers = {step: rng.choice(said) for step, said in AT_A_STEP.items() if step != "rcpt"}
    to = rng.choice(SENT_TO)
    deaf = (rng.choice(["mail", "rcpt", "data", "message", "quit"]),) if rng.random() < 0.1 else ()
    return to, deaf, {**answers, "rcpt": [rng.choice(AT_A_STEP["rcpt"]) for _ in to]}


async def test_what_a_send_says_is_what_the_server_did(monkeypatch, relay):
    """``sent`` exactly when the server accepted the message, ``recipients`` exactly the distinct addresses
    it accepted, ``outcome_unknown`` exactly when the message was handed over (all of it or a part) and no
    answer to it could be read. The server is the witness of all three."""
    relay()                                          # the name of this machine, and the log level
    rng, seen, wrong = random.Random(5321), Counter(), []
    for _ in range(4000):
        to, deaf, answers = _dialogue(rng)
        server = Witness(deaf, **answers)
        monkeypatch.setattr(smtp.socket, "create_connection", lambda *a, server=server: server)
        result = await SENDS["plain"](to)
        seen[server.message] += 1
        if (result["sent"] is not (server.message == "accepted")
                or result.get("recipients", []) != (server.accepted if result["sent"] else [])
                or (result.get("error_class") == "outcome_unknown") is not (server.message == "unanswered")
                or (server.message != "never handed over" and not server.accepted)):
            wrong.append((to, deaf, answers, server.message, server.accepted, result))
    assert not wrong, f"{len(wrong)} of {sum(seen.values())}, the first: {wrong[0]}"
    assert min(seen[said] for said in ("never handed over", "accepted", "refused", "unanswered")) > 200, seen
