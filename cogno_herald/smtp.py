"""
cogno_herald.smtp — SMTP sender (plain, HTML alternative, iCalendar attachment) and config
resolution.

Zero third-party deps — stdlib ``smtplib`` + ``email.mime``, made async via
``asyncio.to_thread`` since smtplib is blocking. Senders never raise: they return
a ``SendResult`` dict so a host scheduler can decide what to do on failure.

Ported from the parent cogno's ``core/email.py``. Logging follows the house
convention: ``key=value`` lazy messages, no handlers configured here.

No log line carries an address. ``event=sent`` logs the recipient COUNT, and every
``event=send_failed`` logs the exception's CLASS, never its message: an SMTP exception's text can
quote the recipients (``SMTPRecipientsRefused`` is a dict of them). The message still reaches the
caller, in ``SendResult["error"]``, which must not be logged either: ``SendResult["error_class"]`` is
the part of it that may be.

``sent`` is the server's own answer to the message, and nothing that happens afterwards changes it:
an accepted message is sent, whatever becomes of the closing ``QUIT``. A connection lost after the
message was handed over and before that answer leaves nobody knowing: ``error_class`` is then
``outcome_unknown``, and a caller that resends on it may deliver the same e-mail twice.
"""

from __future__ import annotations

import asyncio
import logging
import os
import smtplib
import socket
import ssl
from email import encoders
from email.header import Header
from email.message import Message
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, List, Optional, Sequence

from cogno_herald.types import SendResult, SmtpConfig

logger = logging.getLogger(__name__)


def resolve_smtp_config(tenant_config: Optional[dict] = None) -> Optional[SmtpConfig]:
    """Resolve SMTP config: tenant override → environment → ``None``.

    Priority:
      1. ``tenant_config["schedule_config"]["smtp"]`` (per-tenant override)
      2. ``SMTP_*`` environment variables
      3. ``None`` (no email configured — caller skips silently)
    """
    if tenant_config:
        sched = tenant_config.get("schedule_config") or {}
        smtp = sched.get("smtp")
        if smtp and smtp.get("host"):
            return SmtpConfig(
                host=smtp["host"],
                port=int(smtp.get("port", 587)),
                user=smtp.get("user", ""),
                password=smtp.get("password", ""),
                from_email=smtp.get("from_email", smtp.get("user", "")),
                from_name=smtp.get("from_name", ""),
                use_tls=bool(smtp.get("use_tls", True)),
            )

    host = os.getenv("SMTP_HOST", "").strip()
    if host:
        return SmtpConfig(
            host=host,
            port=int(os.getenv("SMTP_PORT", "587")),
            user=os.getenv("SMTP_USER", ""),
            password=os.getenv("SMTP_PASSWORD", ""),
            from_email=os.getenv("SMTP_FROM_EMAIL", os.getenv("SMTP_USER", "")),
            from_name=os.getenv("SMTP_FROM_NAME", "Cogno"),
            use_tls=os.getenv("SMTP_USE_TLS", "true").lower() in ("true", "1", "yes"),
            tls_ca_file=os.getenv("SMTP_TLS_CA_FILE", ""),
            tls_verify=os.getenv("SMTP_TLS_VERIFY", "true").lower() in ("true", "1", "yes"),
        )

    return None


def _clean_recipients(to_list: List[str]) -> List[str]:
    """The addresses to write to, in the order given, each of them once. The server answers per
    ``RCPT`` and ``smtplib`` keeps its refusals per address, so a repeated one could not be told apart."""
    return list(dict.fromkeys(e.strip() for e in to_list if e and e.strip()))


def _error_class(exc: BaseException) -> str:
    """What may be said anywhere of a failed send: the exception's class name, then the SMTP reply's
    code when it has one. A failed connect is named by the socket's own error, and a message whose
    answer never came by the word ``outcome_unknown``. Never a text."""
    if isinstance(exc, _OutcomeUnknown):
        return "outcome_unknown"
    if isinstance(exc, _ConnectFailed):
        exc = exc.__cause__ or exc
    name, code = type(exc).__name__, getattr(exc, "smtp_code", None)
    return f"{name} code={code}" if type(code) is int and 100 <= code <= 599 else name


async def send_plain_email(
    smtp_config: SmtpConfig,
    to_list: List[str],
    subject: str,
    body_text: str,
) -> SendResult:
    """Send a plain-text email. Never raises — returns a ``SendResult``.

    The failure line names the exception's CLASS, never its text (see the module docstring)."""
    recipients = _clean_recipients(to_list)
    if not recipients:
        return SendResult(sent=False, error="no_valid_recipients",
                          error_class="no_valid_recipients")
    try:
        return await asyncio.to_thread(
            _send_smtp, smtp_config, recipients, subject, body_text, None, "invite.ics"
        )
    except Exception as exc:  # noqa: BLE001 — contract: senders never raise
        logger.warning("stage=email event=send_failed kind=plain error=%s", type(exc).__name__)
        return SendResult(sent=False, error=str(exc), error_class=_error_class(exc))


async def send_html_email(
    smtp_config: SmtpConfig,
    to_list: List[str],
    subject: str,
    body_text: str,
    body_html: str,
) -> SendResult:
    """Send ``multipart/alternative``: the plain-text body FIRST, the HTML body SECOND. Never raises.

    The order is the contract. RFC 2046 §5.1.4 makes the LAST part of an alternative the
    preferred one, so a client that renders HTML shows the HTML and every other client shows the
    text. The text part is the very part :func:`send_plain_email` puts on the wire for the same
    ``body_text`` — same headers, same transfer encoding, same bytes.

    The caller hands over BOTH bodies, and herald derives neither from the other. The text is
    often what a person was shown and confirmed before the send, and a text rebuilt here from the
    HTML would be a second rendering nobody saw. Nor does herald sanitise, escape or rewrite the
    HTML: what the caller passes is what the recipient's client renders, so building it safely
    (no script, no external resource, every value escaped) is the caller's job.

    A blank ``body_html`` sends the plain message of :func:`send_plain_email` and logs
    ``kind=plain``. An empty HTML alternative would be the part an HTML client SHOWS: an e-mail
    with no body.

    The failure line names the exception's CLASS, never its text: an SMTP exception's message can
    quote the recipients (``SMTPRecipientsRefused`` is a dict of them), and no line of this
    sender carries an address.
    """
    recipients = _clean_recipients(to_list)
    if not recipients:
        return SendResult(sent=False, error="no_valid_recipients",
                          error_class="no_valid_recipients")
    html = body_html if isinstance(body_html, str) and body_html.strip() else None
    try:
        return await asyncio.to_thread(
            _send_smtp, smtp_config, recipients, subject, body_text, None, "invite.ics", html
        )
    except Exception as exc:  # noqa: BLE001 — contract: senders never raise
        logger.warning("stage=email event=send_failed kind=%s error=%s",
                       "plain" if html is None else "html", type(exc).__name__)
        return SendResult(sent=False, error=str(exc), error_class=_error_class(exc))


async def send_email_with_ics(
    smtp_config: SmtpConfig,
    to_list: List[str],
    subject: str,
    body_text: str,
    ics_content: str,
    ics_filename: str = "invite.ics",
) -> SendResult:
    """Send an email with an iCalendar (.ics) attachment. Never raises.

    The failure line names the exception's CLASS, never its text (see the module docstring)."""
    recipients = _clean_recipients(to_list)
    if not recipients:
        return SendResult(sent=False, error="no_valid_recipients",
                          error_class="no_valid_recipients")
    try:
        return await asyncio.to_thread(
            _send_smtp, smtp_config, recipients, subject, body_text, ics_content, ics_filename
        )
    except Exception as exc:  # noqa: BLE001 — contract: senders never raise
        logger.warning("stage=email event=send_failed kind=ics error=%s", type(exc).__name__)
        return SendResult(sent=False, error=str(exc), error_class=_error_class(exc))


def _from_header(smtp_config: SmtpConfig) -> tuple[str, str]:
    from_name = smtp_config.get("from_name", "")
    from_email = smtp_config.get("from_email", smtp_config.get("user", ""))
    header = f'"{from_name}" <{from_email}>' if from_name else from_email
    return from_email, header


def _tls_context(smtp_config: SmtpConfig) -> ssl.SSLContext:
    """The STARTTLS context — VERIFYING by default.

    Bare ``starttls()`` builds an ``ssl._create_stdlib_context()``: check_hostname=False,
    CERT_NONE on Python ≤3.12. That is encryption an active MITM can transparently terminate,
    on a session carrying the SMTP password and every OTP we mail — so the default here
    verifies the chain and the hostname.

    Two escape hatches for relays a public CA cannot vouch for, in order of preference:
    ``tls_ca_file`` (trust a private CA — still verified), and ``tls_verify=False`` (encrypt
    without verifying). The latter is a last resort and says so in the log; it is still better
    than the alternative operators otherwise reach for, ``use_tls=false``, which drops
    encryption altogether."""
    ca_file = (smtp_config.get("tls_ca_file", "") or "").strip()
    if ca_file:
        return ssl.create_default_context(cafile=ca_file)
    if not smtp_config.get("tls_verify", True):
        logger.warning("stage=email event=tls_verification_disabled host=%s — the SMTP session "
                       "is encrypted but unauthenticated; prefer tls_ca_file",
                       smtp_config.get("host", "?"))
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


#: IPv4 first with a short cap on the TCP CONNECT only, then the default path (IPv6/any) — smtplib
#: connects sequentially, family by family, with no happy eyeballs. The greeting and the whole
#: session keep ``_SESSION_TIMEOUT_S`` (RFC 5321 §4.5.3.2.1 lets a server delay its 220 greeting).
_CONNECT_IPV4_S = 3.0
_CONNECT_FALLBACK_S = 8.0
_SESSION_TIMEOUT_S = 30.0


class _ConnectFailed(OSError):
    """The TCP connect itself failed — nothing was sent and no greeting was read."""


class _OutcomeUnknown(smtplib.SMTPException):
    """The message was handed over and the server's answer to it was never read, or was no answer."""


class _SMTP(smtplib.SMTP):
    """``smtplib.SMTP`` whose TCP CONNECT has its own short cap; the greeting and the session keep
    the session timeout (RFC 5321 §4.5.3.2.1 lets a server delay its 220 by up to five minutes).

    Capping the whole connect at a few seconds would retry a relay that greets slowly (a tarpit /
    greet-pause, or a tenant's own SMTP), so the short cap is on ``create_connection`` alone; the
    socket is then widened to the session timeout before the greeting is read.

    It also tells a message that was REFUSED from one whose answer never came (see :meth:`data`).
    """

    connect_timeout: float = _CONNECT_FALLBACK_S
    _message_unanswered: bool = False   # the last reply was the 354 that asks for the message
    _host: str   # set by SMTP.__init__ from its host argument; STARTTLS verifies the cert against it

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        try:
            sock = socket.create_connection((host, port), self.connect_timeout, self.source_address)
        except OSError as exc:   # the TCP connect failed — nothing sent, no greeting read
            raise _ConnectFailed(type(exc).__name__) from exc
        sock.settimeout(timeout)   # the greeting and the whole session keep _SESSION_TIMEOUT_S
        return sock

    def getreply(self) -> "tuple[int, bytes]":
        code, text = super().getreply()
        self._message_unanswered = code == 354
        return code, text

    def rcpt(self, recip: str, options: "Sequence[str]" = ()) -> "tuple[int, bytes]":
        """RCPT, where any 2yz is an acceptance (RFC 5321 §4.2.1): 252 says that the server cannot verify
        the address and takes the message for it. It is returned as 250, because ``sendmail`` counts every
        code other than 250 and 251 as a refusal."""
        code, text = super().rcpt(recip, options)
        return (250 if 200 <= code <= 299 else code), text

    def data(self, msg: Any) -> "tuple[int, bytes]":
        """DATA, and what the server did with the message, by the first digit of its answer (RFC 5321
        §4.2.1): 2yz took it, 4yz and 5yz did not.

        ``smtplib`` reports a connection lost between the 354 and that answer exactly as it reports one
        lost before the message was handed over. Only the second is safe to try again, so the first
        raises ``_OutcomeUnknown``; so does an answer that is none of the three. A 2yz other than 250
        is returned as 250, the only one ``sendmail`` takes for an acceptance.

        Only a 354 that answers DATA asks for the message: one that answered an earlier command is
        forgotten here.
        """
        self._message_unanswered = False
        try:
            code, text = super().data(msg)
        except Exception as exc:
            if self._message_unanswered:
                raise _OutcomeUnknown("no answer to the message") from exc
            raise
        if 200 <= code <= 299:
            return 250, text
        if not 400 <= code <= 599:
            raise _OutcomeUnknown("no answer to the message")
        return code, text


def _dial(host: str, port: int, *, connect_timeout: float,
          source_address: Optional[tuple] = None) -> smtplib.SMTP:
    """Open and greet one SMTP connection: a short cap on the TCP connect, the session timeout on
    the greeting and the rest. A connect failure raises ``_ConnectFailed``; a greeting that never
    comes, or a non-220 reply, raises past the caller — the connection existed, so it is not a
    connect to retry.
    """
    server = _SMTP(timeout=_SESSION_TIMEOUT_S, source_address=source_address)   # no host → no connect yet
    server._host = host   # what SMTP.__init__ sets from its host argument; STARTTLS verifies the certificate against it
    server.connect_timeout = connect_timeout
    code, msg = server.connect(host, port)
    if code != 220:
        server.close()
        raise smtplib.SMTPConnectError(code, msg)
    return server


def _open(host: str, port: int) -> smtplib.SMTP:
    """Open the SMTP connection, trying IPv4 first — a short cap on the TCP connect only.

    ``smtplib`` connects family by family in ``getaddrinfo`` order (IPv6 first), in series, with no
    happy eyeballs, so a broken IPv6 route costs the whole connect cap before the IPv4 attempt. Try
    IPv4 first (source bound to the ``0.0.0.0`` wildcard) under a short connect cap; on a TCP
    connect failure — nothing sent, no greeting read — fall back to the default path (IPv6/any)
    under a longer connect cap.

    Only the TCP CONNECT is capped short and retried. The greeting (RFC 5321 §4.5.3.2.1 lets a
    server delay its 220) and the whole session keep the session timeout, and a failure once the
    connection exists — a slow or absent greeting, a non-220 reply, STARTTLS, login, the send — is
    never retried: the connection existed and the message could then go out twice.

    ``SMTP.sock`` is ``Optional``: should a connect return without a socket, it is a broken
    connection, not a session to proceed with — raise ``SMTPServerDisconnected`` (an ``OSError``).
    """
    try:
        server = _dial(host, port, connect_timeout=_CONNECT_IPV4_S, source_address=("0.0.0.0", 0))
    except _ConnectFailed as exc:   # the TCP connect failed — nothing sent, no greeting read
        # The class of the socket's own error, which `_get_socket` chained; never a text.
        logger.info("stage=email event=smtp_ipv4_connect_failed error=%s",
                    type(exc.__cause__ or exc).__name__)
        server = _dial(host, port, connect_timeout=_CONNECT_FALLBACK_S)
    if server.sock is None:
        raise smtplib.SMTPServerDisconnected("no socket after connect")
    server.sock.settimeout(_SESSION_TIMEOUT_S)   # the session (STARTTLS, login, DATA) keeps 30 s
    return server


def _connect(smtp_config: SmtpConfig) -> smtplib.SMTP:
    host = smtp_config["host"]
    port = smtp_config.get("port", 587)
    server = _open(host, port)
    server.ehlo()
    if smtp_config.get("use_tls", True):
        server.starttls(context=_tls_context(smtp_config))
        server.ehlo()
    user = smtp_config.get("user", "")
    password = smtp_config.get("password", "")
    if user and password:
        server.login(user, password)
    return server


def _close(server: smtplib.SMTP) -> None:
    """End the session. The outcome of the send is already settled, so no failure here changes it: a
    relay that drops the connection, or never answers the QUIT, has taken the message all the same."""
    try:
        server.quit()
    except Exception as exc:  # noqa: BLE001 — a message already accepted would be sent again
        logger.info("stage=email event=smtp_close_failed error=%s", type(exc).__name__)


def _wire_bytes(msg: Message) -> bytes:
    """The message as SMTP carries it: every line ended by CRLF.

    RFC 5321 §2.3.8: a client MUST NOT send a bare LF. ``as_bytes()`` under the message's own
    policy (compat32) ends lines in ``\\n``, and ``smtplib.SMTP.sendmail`` sends ``bytes`` exactly
    as given — it fixes line ends only for a ``str``. A server that reads CRLF lines then takes the
    whole message for ONE line and refuses it past 998 octets (aiosmtpd: ``500 Line too long``), so
    every message over about a kilobyte failed while a small one went through.

    Only the line separator changes: the same policy otherwise, so the same headers, the same
    transfer encoding of every part (base64) and the same encoded bytes."""
    return msg.as_bytes(policy=msg.policy.clone(linesep="\r\n"))


def _send_smtp(
    smtp_config: SmtpConfig,
    recipients: List[str],
    subject: str,
    body_text: str,
    ics_content: Optional[str],
    ics_filename: str,
    body_html: Optional[str] = None,
) -> SendResult:
    """Blocking SMTP send — runs inside ``asyncio.to_thread``.

    ``body_html`` (only without ``ics_content``) makes the message ``multipart/alternative``:
    the text part exactly as the plain message carries it, then the HTML part. All three kinds
    go out through :func:`_wire_bytes`.

    Returning means that the server took the message. ``recipients`` names the ones it took it FOR:
    it may refuse some of them and accept the message for the others."""
    from_email, from_header = _from_header(smtp_config)

    kind = "plain"
    if ics_content is None and body_html is not None:
        msg: MIMEText | MIMEMultipart = MIMEMultipart("alternative")
        msg.attach(MIMEText(body_text, "plain", "utf-8"))
        msg.attach(MIMEText(body_html, "html", "utf-8"))
        kind = "html"
    elif ics_content is None:
        msg = MIMEText(body_text, "plain", "utf-8")
    else:
        kind = "ics"
        msg = MIMEMultipart("mixed")
        msg.attach(MIMEText(body_text, "plain", "utf-8"))
        method_val = "CANCEL" if "METHOD:CANCEL" in ics_content else "REQUEST"
        ics_part = MIMEBase("text", "calendar", method=method_val, name=ics_filename, charset="UTF-8")
        ics_part.set_payload(ics_content.encode("utf-8"))
        encoders.encode_base64(ics_part)
        ics_part.add_header("Content-Disposition", "attachment", filename=ics_filename)
        msg.attach(ics_part)

    msg["From"] = str(Header(from_header, "utf-8"))
    msg["To"] = str(Header(", ".join(recipients), "utf-8"))
    msg["Subject"] = str(Header(subject, "utf-8"))

    server = _connect(smtp_config)
    try:
        refused = server.sendmail(from_email, recipients, _wire_bytes(msg)) or {}
    finally:
        _close(server)

    taken = [address for address in recipients if address not in refused]
    logger.info("stage=email event=sent recipients=%d kind=%s", len(taken), kind)
    return SendResult(sent=True, recipients=taken)
