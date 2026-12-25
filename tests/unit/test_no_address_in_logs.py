"""No log line carries an address, nor the text of an exception that can quote one.

The rule: a line says WHICH event and HOW MUCH (an event name, a kind, a count, an exception's
class), never text somebody else wrote. An e-mail address is personal data, and an SMTP
exception's message can quote the recipients (``SMTPRecipientsRefused`` is a dict of them).

Every log call of the package is driven here with a SENTINEL address, at DEBUG, and the sentinel
must appear in no record: not in the rendered message and not in the arguments a structured
handler might serialise on its own. Three controls keep the absence honest:

- each driver must PRODUCE the line it is for (an absence over a line that never ran proves
  nothing);
- a failed send must name the exception's class (``error=SMTPRecipientsRefused``), so the line
  still says what went wrong;
- the check itself must catch a PLANTED address, in the message and in the arguments.

The list of drivers is not trusted either: :func:`test_every_log_call_is_driven` reads the log
calls of the package from its source (module, function, event) and fails a call no driver
reaches, so a new line arrives with its sentinel case or does not arrive.

A driver only shows the text its fake raises. So the last section reads the source once more, and
refuses a log call, or the building of an error, that reads a caught exception for more than its
class, whatever its text would have been.
"""

from __future__ import annotations

import ast
import logging
import re
import smtplib
import textwrap
from pathlib import Path
from typing import Awaitable, Callable

import pytest

import cogno_herald
from cogno_herald import InMemoryOTPStore, OtpService, smtp
from cogno_herald.smtp import send_email_with_ics, send_html_email, send_plain_email

SENTINEL = "qorvane.tilmerk@sentinel-zq7.example"
LOCAL, DOMAIN = SENTINEL.split("@")

CONFIG = {"host": "relay.example.test", "port": 587, "user": "u", "password": "p",
          "from_email": "from@relay.example.test", "from_name": "Cogno", "use_tls": True}
ICS = "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nEND:VCALENDAR\r\n"

PKG = Path(cogno_herald.__file__).parent
LOGGERS = ("cogno_herald.otp", "cogno_herald.smtp")
_EVENT = re.compile(r"event=(\w+)")
_REAL_SMTP = smtp._SMTP       # the fixture below swaps it for a fake in every test


class _FakeSock:
    def settimeout(self, timeout): ...


class FakeSMTP:
    """Stands in for ``smtp._SMTP``: ``_dial`` builds it with no host, then calls ``connect``."""

    def __init__(self, timeout=None, source_address=None):
        self.sock = _FakeSock()
        self.source_address = source_address
        self.connect_timeout = None
    def connect(self, host, port):
        self.sock = _FakeSock()
        return (220, b"ok")
    def ehlo(self): ...
    def starttls(self, context=None): ...
    def login(self, user, password): ...
    def sendmail(self, from_email, recipients, payload): ...
    def quit(self): ...
    def close(self): ...


class _IPv4BrokenSMTP(FakeSMTP):
    """The IPv4-first connect fails (a broken route); the fallback one connects. The failure path
    logs ``event=smtp_ipv4_connect_failed`` — and it must carry no address."""

    def connect(self, host, port):
        if self.source_address is not None:
            raise smtp._ConnectFailed("ConnectionRefusedError")
        return super().connect(host, port)


class RefusingSMTP(FakeSMTP):
    """The server refuses every recipient: the exception's text quotes each one of them."""

    def sendmail(self, from_email, recipients, payload):
        raise smtplib.SMTPRecipientsRefused(
            {r: (550, f"5.1.1 <{r}>: recipient unknown".encode()) for r in recipients})


@pytest.fixture(autouse=True)
def _fake_smtp(monkeypatch):
    monkeypatch.setattr(smtp, "_SMTP", FakeSMTP)


# ── the check ─────────────────────────────────────────────────────────────────────────────────

def _leaks(records: list[logging.LogRecord]) -> list[str]:
    """Every record that carries the sentinel, or a part of it, anywhere a handler can print."""
    out = []
    for r in records:
        surfaces = (r.getMessage(), repr(r.args), r.exc_text or "", repr(r.exc_info or ""))
        for needle in (SENTINEL, LOCAL, DOMAIN):
            if any(needle in s for s in surfaces):
                out.append(f"{r.name}:{r.funcName}: {r.getMessage()!r}")
                break
    return out


def _event(r: logging.LogRecord) -> str:
    m = _EVENT.search(r.msg if isinstance(r.msg, str) else "")
    return m.group(1) if m else ""


# ── the drivers: one per log call, each over the sentinel address ────────────────────────────

async def _sender_ok(to, subject, body):
    return True


async def _sender_fails(to, subject, body):
    return False


async def _otp_insecure_store(monkeypatch):
    OtpService(InMemoryOTPStore())


async def _otp_no_sender(monkeypatch):
    await OtpService(InMemoryOTPStore()).send(SENTINEL)


async def _otp_sent(monkeypatch):
    await OtpService(InMemoryOTPStore(), sender=_sender_ok).send(SENTINEL)


async def _otp_send_failed(monkeypatch):
    await OtpService(InMemoryOTPStore(), sender=_sender_fails).send(SENTINEL)


async def _otp_mock_bypass(monkeypatch):
    assert await OtpService(InMemoryOTPStore(), mock_code="424242").verify(SENTINEL, "424242")


async def _otp_burned(monkeypatch):
    svc = OtpService(InMemoryOTPStore(), max_verify=1)
    await svc.send(SENTINEL)
    await svc.verify(SENTINEL, "x")
    assert await svc.verify(SENTINEL, "x") is False


async def _otp_checked(monkeypatch):
    svc = OtpService(InMemoryOTPStore())
    await svc.send(SENTINEL)
    assert await svc.verify(SENTINEL, await svc.store.get(f"otp:{SENTINEL}"), consume=False)


async def _otp_verified(monkeypatch):
    svc = OtpService(InMemoryOTPStore())
    await svc.send(SENTINEL)
    assert await svc.verify(SENTINEL, await svc.store.get(f"otp:{SENTINEL}"))


async def _otp_verify_failed(monkeypatch):
    svc = OtpService(InMemoryOTPStore())
    await svc.send(SENTINEL)
    assert await svc.verify(SENTINEL, "x") is False


async def _smtp_sent_plain(monkeypatch):
    assert (await send_plain_email(CONFIG, [SENTINEL], "S", "body"))["sent"]


async def _smtp_sent_html(monkeypatch):
    assert (await send_html_email(CONFIG, [SENTINEL], "S", "body", "<p>body</p>"))["sent"]


async def _smtp_sent_ics(monkeypatch):
    assert (await send_email_with_ics(CONFIG, [SENTINEL], "S", "body", ICS))["sent"]


async def _smtp_failed_plain(monkeypatch):
    monkeypatch.setattr(smtp, "_SMTP", RefusingSMTP)
    assert not (await send_plain_email(CONFIG, [SENTINEL], "S", "body"))["sent"]


async def _smtp_failed_html(monkeypatch):
    monkeypatch.setattr(smtp, "_SMTP", RefusingSMTP)
    assert not (await send_html_email(CONFIG, [SENTINEL], "S", "body", "<p>body</p>"))["sent"]


async def _smtp_failed_ics(monkeypatch):
    monkeypatch.setattr(smtp, "_SMTP", RefusingSMTP)
    assert not (await send_email_with_ics(CONFIG, [SENTINEL], "S", "body", ICS))["sent"]


async def _smtp_tls_unverified(monkeypatch):
    cfg = dict(CONFIG, tls_verify=False)
    assert (await send_plain_email(cfg, [SENTINEL], "S", "body"))["sent"]


async def _smtp_ipv4_connect_failed(monkeypatch):
    monkeypatch.setattr(smtp, "_SMTP", _IPv4BrokenSMTP)
    assert (await send_plain_email(CONFIG, [SENTINEL], "S", "body"))["sent"]


# (driver, the line it must produce: logger, function, event)
DRIVERS: dict[str, tuple[Callable[..., Awaitable[None]], tuple[str, str, str]]] = {
    "otp_insecure_store": (_otp_insecure_store, ("cogno_herald.otp", "__init__", "insecure_store")),
    "otp_no_sender": (_otp_no_sender, ("cogno_herald.otp", "send", "no_sender")),
    "otp_code_debug": (_otp_no_sender, ("cogno_herald.otp", "send", "code_debug")),
    "otp_sent": (_otp_sent, ("cogno_herald.otp", "send", "sent")),
    "otp_send_failed": (_otp_send_failed, ("cogno_herald.otp", "send", "send_failed")),
    "otp_mock_bypass": (_otp_mock_bypass, ("cogno_herald.otp", "verify", "mock_bypass")),
    "otp_burned": (_otp_burned, ("cogno_herald.otp", "verify", "burned")),
    "otp_checked": (_otp_checked, ("cogno_herald.otp", "verify", "checked")),
    "otp_verified": (_otp_verified, ("cogno_herald.otp", "verify", "verified")),
    "otp_verify_failed": (_otp_verify_failed, ("cogno_herald.otp", "verify", "verify_failed")),
    "smtp_sent_plain": (_smtp_sent_plain, ("cogno_herald.smtp", "_send_smtp", "sent")),
    "smtp_sent_html": (_smtp_sent_html, ("cogno_herald.smtp", "_send_smtp", "sent")),
    "smtp_sent_ics": (_smtp_sent_ics, ("cogno_herald.smtp", "_send_smtp", "sent")),
    "smtp_failed_plain": (_smtp_failed_plain, ("cogno_herald.smtp", "send_plain_email", "send_failed")),
    "smtp_failed_html": (_smtp_failed_html, ("cogno_herald.smtp", "send_html_email", "send_failed")),
    "smtp_failed_ics": (_smtp_failed_ics, ("cogno_herald.smtp", "send_email_with_ics", "send_failed")),
    "smtp_tls_unverified": (_smtp_tls_unverified,
                            ("cogno_herald.smtp", "_tls_context", "tls_verification_disabled")),
    "smtp_ipv4_connect_failed": (_smtp_ipv4_connect_failed,
                                 ("cogno_herald.smtp", "_open", "smtp_ipv4_connect_failed")),
}


async def _drive(name, monkeypatch, caplog) -> list[logging.LogRecord]:
    caplog.clear()
    for lg in LOGGERS:
        caplog.set_level(logging.DEBUG, logger=lg)
    await DRIVERS[name][0](monkeypatch)
    return [r for r in caplog.records if r.name in LOGGERS]


def _line(records, want) -> list[logging.LogRecord]:
    return [r for r in records if (r.name, r.funcName, _event(r)) == want]


@pytest.mark.parametrize("name", sorted(DRIVERS))
async def test_no_line_carries_the_address(name, monkeypatch, caplog):
    records = await _drive(name, monkeypatch, caplog)
    want = DRIVERS[name][1]
    # Control: the line this case is for RAN. An absence over a line that never ran is no proof.
    assert _line(records, want), f"{name}: the line {want} was not emitted"
    assert _leaks(records) == []


@pytest.mark.parametrize("name", ["smtp_failed_plain", "smtp_failed_html", "smtp_failed_ics"])
async def test_a_failed_send_names_the_exception_class(name, monkeypatch, caplog):
    """Control: without the text, the line still says WHAT went wrong — the exception's class."""
    records = await _drive(name, monkeypatch, caplog)
    (line,) = _line(records, DRIVERS[name][1])
    assert "error=SMTPRecipientsRefused" in line.getMessage()


def test_the_check_sees_a_planted_address(caplog):
    """Control: the check catches the sentinel in the message, in the arguments, and in a part."""
    planted = logging.getLogger("cogno_herald.otp")
    with caplog.at_level(logging.DEBUG, logger="cogno_herald.otp"):
        planted.info("stage=otp event=planted email=%s", SENTINEL)
        assert len(_leaks(caplog.records)) == 1
        caplog.clear()
        planted.info("stage=otp event=planted domain=%s", DOMAIN)
        assert len(_leaks(caplog.records)) == 1
        caplog.clear()

        class Quiet:   # renders clean, but a handler that serialises the arguments sees it
            def __str__(self):
                return "x"

            def __repr__(self):
                return f"Quiet({SENTINEL!r})"

        planted.info("stage=otp event=planted error=%s", Quiet())
        assert SENTINEL not in caplog.records[0].getMessage()
        assert len(_leaks(caplog.records)) == 1


# ── the drivers cover every log call of the package, read from the source ────────────────────

_LEVELS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log"}


def _source_log_calls() -> set[tuple[str, str, str]]:
    """(logger, enclosing function, event) of every ``logger.<level>(...)`` call in the package."""
    found: set[tuple[str, str, str]] = set()

    class V(ast.NodeVisitor):
        def __init__(self, mod: str):
            self.mod, self.stack = mod, []

        def _fn(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_FunctionDef = visit_AsyncFunctionDef = _fn

        def visit_Call(self, node):
            f = node.func
            if (isinstance(f, ast.Attribute) and f.attr in _LEVELS
                    and isinstance(f.value, ast.Name) and f.value.id == "logger"):
                first = node.args[0] if node.args else None
                text = first.value if isinstance(first, ast.Constant) else ""
                m = _EVENT.search(text if isinstance(text, str) else "")
                found.add((self.mod, self.stack[-1] if self.stack else "<module>",
                           m.group(1) if m else "<no event>"))
            self.generic_visit(node)

    for path in sorted(PKG.glob("*.py")):
        V(f"cogno_herald.{path.stem}").visit(ast.parse(path.read_text(encoding="utf-8")))
    return found


def test_every_log_call_is_driven():
    calls = _source_log_calls()
    assert len(calls) >= 14, f"the source reader found only {len(calls)} log calls"
    driven = {want for _, want in DRIVERS.values()}
    assert calls - driven == set(), "a log call no sentinel case drives"
    assert driven - calls == set(), "a driver for a log call the source no longer has"


# ── nor the text of ANY exception: what each line and each raise reads, from the source ──────

#: What may be read of a caught exception: its class, and a test on it.
_SAFE_CALLS = {"type", "isinstance"}
#: Parameters that hold an exception by name, when no annotation says so.
_EXCEPTION_PARAMETERS = {"exc", "err", "error", "exception"}
_Function = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_Binding = (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor,
            ast.comprehension)


def _called(node: ast.AST) -> str:
    """The last name of what a call calls: ``warning`` for ``log.warning(...)``."""
    func = getattr(node, "func", None)
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _reads(node: ast.AST, tainted: "set[str]") -> bool:
    """Does ``node`` read a caught exception for more than its class?"""
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in _SAFE_CALLS:
            return False
        name = _called(node)
        if name in ("format_exc", "exc_info") or (name == "exception" and not node.args):
            return True                       # traceback.format_exc(), sys.exc_info(), task.exception()
    if isinstance(node, (ast.Name, ast.Attribute)) and ast.unparse(node) in tainted:
        return True
    return any(_reads(child, tainted) for child in ast.iter_child_nodes(node))


def _bound(target: "ast.AST | None") -> "set[str]":
    """The names an assignment to ``target`` writes: ``self.last`` is one, ``self`` is not."""
    if isinstance(target, (ast.Name, ast.Attribute)):
        return {ast.unparse(target)}
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(_bound(t) for t in target.elts))
    return _bound(getattr(target, "value", None)) if target is not None else set()


def _tainted(scope: "list[ast.AST]") -> "set[str]":
    """The names of ``scope`` that hold an exception, or something made out of one."""
    nodes = [node for top in scope for node in ast.walk(top)]
    found = {n.name for n in nodes if isinstance(n, ast.ExceptHandler) and n.name}
    for node in nodes:
        if isinstance(node, _Function):
            for arg in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]:
                said = ast.unparse(arg.annotation) if arg.annotation else ""
                if arg.arg in _EXCEPTION_PARAMETERS or "Exception" in said or "Error" in said:
                    found.add(arg.arg)
    while True:                               # an assignment carries it on, so read until it settles
        before = len(found)
        for node in nodes:
            if isinstance(node, _Binding):
                value = getattr(node, "iter", None) or getattr(node, "value", None)
                if value is not None and _reads(value, found):
                    targets = getattr(node, "targets", None) or [getattr(node, "target", None)]
                    found |= set().union(*(_bound(t) for t in targets))
        if len(found) == before:
            return found


def _is_sink(node: ast.AST) -> bool:
    """A log call, a ``print`` or a ``warnings.warn``, or the building of an error to raise."""
    if not isinstance(node, ast.Call):
        return False
    name = _called(node)
    if name == "with_traceback":
        return False                          # the same exception, going on
    if isinstance(node.func, ast.Attribute) and name in _LEVELS and node.args:
        return True
    return name == "print" or name.endswith(("Error", "Exception"))


def _offences(source: str) -> "list[str]":
    """``line: text`` of every sink of ``source`` that carries an exception's text."""
    tree = ast.parse(source)
    functions = [n for n in ast.walk(tree) if isinstance(n, _Function)]
    outside = [n for n in tree.body if not isinstance(n, (*_Function, ast.ClassDef))]
    out: "dict[int, str]" = {}
    for scope in [*([f] for f in functions), outside]:
        names = _tainted(scope)
        nodes = [node for top in scope for node in ast.walk(top)]
        raised = {id(n.exc) for n in nodes if isinstance(n, ast.Raise)}
        for node in nodes:
            if not (_is_sink(node) or (id(node) in raised and isinstance(node, ast.Call)
                                       and _called(node) != "with_traceback")):
                continue
            assert isinstance(node, ast.Call)
            traced = _called(node) == "exception" or any(
                k.arg in ("exc_info", "stack_info")
                and not (isinstance(k.value, ast.Constant) and not k.value.value)
                for k in node.keywords)
            if traced or any(_reads(a, names) for a in [*node.args, *node.keywords]):
                out[node.lineno] = f"{node.lineno}: {' '.join(ast.unparse(node).split())}"
    return [out[line] for line in sorted(out)]


def _modules() -> "list[Path]":
    return sorted(PKG.rglob("*.py"))


def test_no_module_writes_an_exceptions_text():
    """No allow-list: a line that would need one is a line to write differently. ``SendResult`` is
    neither a line nor a raise: its ``error`` is the caller's, and `LOGGING.md` says what it holds."""
    found = [f"{path.relative_to(PKG)}:{line}" for path in _modules()
             for line in _offences(path.read_text(encoding="utf-8"))]
    assert found == [], "name the exception's class (type(exc).__name__), never its text"


def test_the_reader_reads_the_package():
    """Control: a reader that found no module, or no log call, would pass over anything."""
    nodes = [n for path in _modules() for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))]
    assert sum(_is_sink(n) for n in nodes) >= 14
    assert sum(isinstance(n, ast.ExceptHandler) and bool(n.name) for n in nodes) >= 4


@pytest.mark.parametrize("line", [
    'log.warning("event=x error=%s", exc)',
    'log.warning("event=x error=%s", str(exc))',
    'log.warning("event=x error=%r", exc.args)',
    'log.warning(f"event=x error={exc}")',
    'log.warning("event=x error=" + repr(exc))',
    'log.warning("event=x", extra={"error": exc})',
    'log.warning("event=x", exc_info=True)',
    'log.exception("event=x")',
    'self._log.error("event=x body=%s", exc.response.text)',
    'text = str(exc)[:80]; log.info("event=x error=%s", text)',
    'log.info("event=x error=%s", traceback.format_exc())',
    'self.last = exc; log.info("event=x error=%s", self.last)',
    'print(exc)',
    'raise ValueError(f"refused: {exc}")',
    'raise Refused("refused", exc) from exc',
    'failure = ValueError(str(exc)); raise failure',
])
def test_the_reader_sees_a_planted_line(line):
    source = "try:\n    work()\nexcept Exception as exc:\n" + textwrap.indent(
        line.replace("; ", "\n"), "    ")
    assert len(_offences(source)) == 1, line
    inside = "def f(self):\n" + textwrap.indent(source, "    ")
    assert len(_offences(inside)) == 1, line


def test_the_reader_sees_an_exception_that_arrived_as_an_argument():
    assert _offences("def warn(log, failure: Exception):\n    log.info('event=x %s', failure)")
    assert _offences("def warn(log, exc):\n    log.info('event=x %s', exc)")


@pytest.mark.parametrize("line", [
    'log.warning("event=x error=%s", type(exc).__name__)',
    'log.warning("event=x error=%s", type(exc.__cause__ or exc).__name__)',
    'result = SendResult(sent=False, error=str(exc))',
    'log.warning("event=x left=%s", isinstance(exc, OSError))',
    'log.warning("event=x key=%s", key)',
    'raise Refused(type(exc).__name__) from exc',
    'raise exc.with_traceback(None)',
    'self.last = exc; raise Refused(f"after {self.tries} tries")',
    'raise',
])
def test_the_reader_leaves_a_clean_line_alone(line):
    """The other control: a reader that refused everything would prove nothing either."""
    body = textwrap.indent(line.replace("; ", "\n"), "    ")
    assert _offences(f"try:\n    work()\nexcept Exception as exc:\n{body}") == []


async def test_a_failed_connect_is_named_by_the_class_of_the_sockets_error(monkeypatch, caplog):
    """The real ``_SMTP`` over a socket that refuses, with an address in the error's text."""
    def refuse(address, timeout, source_address):
        raise ConnectionRefusedError(111, f"refused for {SENTINEL}")

    monkeypatch.setattr(smtp, "_SMTP", _REAL_SMTP)
    monkeypatch.setattr(smtp.socket, "create_connection", refuse)
    monkeypatch.setattr(smtp.socket, "getfqdn", lambda name="": "sender.example")   # no DNS here
    with caplog.at_level(logging.DEBUG, logger="cogno_herald.smtp"):
        assert not (await send_plain_email(CONFIG, [SENTINEL], "S", "body"))["sent"]
    assert [r.getMessage() for r in caplog.records] == [
        "stage=email event=smtp_ipv4_connect_failed error=ConnectionRefusedError",
        "stage=email event=send_failed kind=plain error=_ConnectFailed"]
    assert _leaks(caplog.records) == []


async def test_a_failed_connect_never_prints_what_its_error_says(monkeypatch, caplog):
    """Whatever the connect's error was built with, the line has its class."""
    class Speaks(FakeSMTP):
        def connect(self, host, port):
            if self.source_address is not None:
                raise smtp._ConnectFailed(f"no route to {SENTINEL}")
            return super().connect(host, port)

    monkeypatch.setattr(smtp, "_SMTP", Speaks)
    with caplog.at_level(logging.DEBUG, logger="cogno_herald.smtp"):
        assert (await send_plain_email(CONFIG, [SENTINEL], "S", "body"))["sent"]
    (line,) = _line(caplog.records, ("cogno_herald.smtp", "_open", "smtp_ipv4_connect_failed"))
    assert line.getMessage().endswith("error=_ConnectFailed")
    assert _leaks(caplog.records) == []
