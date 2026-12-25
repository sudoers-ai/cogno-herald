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
import base64
import logging
import re
import smtplib
import textwrap
from pathlib import Path
from typing import Awaitable, Callable, Iterator

import pytest

import cogno_herald
from cogno_herald import InMemoryOTPStore, OtpService, smtp
from cogno_herald.smtp import send_email_with_ics, send_html_email, send_plain_email

SENTINEL = "qorvane.tilmerk@sentinel-zq7.example"
LOCAL, DOMAIN = SENTINEL.split("@")
PASSWORD = "mq4-hollin-77"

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


async def _smtp_close_failed(monkeypatch):
    class Drops(FakeSMTP):
        def quit(self):
            raise smtplib.SMTPServerDisconnected(f"closed on {SENTINEL}")

    monkeypatch.setattr(smtp, "_SMTP", Drops)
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
    "smtp_close_failed": (_smtp_close_failed, ("cogno_herald.smtp", "_close", "smtp_close_failed")),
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


def _sources() -> "dict[str, str]":
    return {path.stem: path.read_text(encoding="utf-8") for path in sorted(PKG.glob("*.py"))}


def _source_log_calls(sources: "dict[str, str]") -> set[tuple[str, str, str]]:
    """(logger, enclosing function, event) of every log call in the package, whatever name the logger
    or its method goes by, and wherever in the call the message is (``msg=`` is one)."""
    found: set[tuple[str, str, str]] = set()
    writers = _Package(list(sources.values())).writers

    class V(ast.NodeVisitor):
        def __init__(self, mod: str):
            self.mod, self.stack = mod, []

        def _fn(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_FunctionDef = visit_AsyncFunctionDef = _fn

        def visit_Call(self, node):
            given = [*node.args, *(k.value for k in node.keywords)]
            if given and any(_writes(f, writers) for f in [node.func, *node.args]):
                texts = [a.value for a in given if isinstance(a, ast.Constant) and isinstance(a.value, str)]
                events = [m.group(1) for m in map(_EVENT.search, texts) if m]
                found.add((self.mod, self.stack[-1] if self.stack else "<module>",
                           events[0] if events else "<no event>"))
            self.generic_visit(node)

    for stem, source in sources.items():
        V(f"cogno_herald.{stem}").visit(ast.parse(source))
    return found


def test_every_log_call_is_driven():
    calls = _source_log_calls(_sources())
    assert len(calls) >= 14, f"the source reader found only {len(calls)} log calls"
    driven = {want for _, want in DRIVERS.values()}
    assert calls - driven == set(), "a log call no sentinel case drives"
    assert driven - calls == set(), "a driver for a log call the source no longer has"


@pytest.mark.parametrize("line", [
    'logger.info("event=sent")',
    'logger.info(msg="event=sent")',
    'logger.log(20, "event=sent")',
    'log.info("event=sent")',
    'self._log.info("event=sent")',
    'say("event=sent")',
    'getattr(logger, level)("event=sent")',
    'loop.call_soon(logger.info, "event=sent")',
])
def test_the_source_reader_finds_a_log_call_by_any_name(line):
    """Control: a line written through another name must not arrive without its sentinel case."""
    source = f"say = logger.info\ndef send(self):\n    {line}"
    assert _source_log_calls({"smtp": source}) == {("cogno_herald.smtp", "send", "sent")}
    assert _source_log_calls({"smtp": source.replace('"event=sent"', "text")}) == {
        ("cogno_herald.smtp", "send", "<no event>")}


# ── nor the text of ANY exception: what each line and each raise reads, from the source ──────

#: What may be read of a caught exception: its class, a test on it, and how many there are.
_SAFE_CALLS = {"type", "isinstance", "len"}
#: Parameters that hold an exception by name, when no annotation says so.
_EXCEPTION_PARAMETERS = {"exc", "err", "error", "exception"}
_Function = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_Binding = (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor,
            ast.comprehension)
#: What `traceback` prints by itself: the text of the exception being handled.
_PRINTERS = {"print_exc", "print_exception", "print_last"}
_METHODS = _LEVELS | _PRINTERS
#: What writes with no logger at all.
_BARE = {"print", *(f"{at}{name}.write" for at in ("", "sys.") for name in ("stderr", "stdout"))}
#: Methods that put what they are given inside the object they are called on.
_KEEPERS = {"append", "appendleft", "add", "extend", "insert", "update", "setdefault"}


def _called(node: ast.AST) -> str:
    """The last name of what a call calls: ``warning`` for ``log.warning(...)``."""
    func = getattr(node, "func", None)
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _said(node: ast.AST) -> str:
    """A name as the source writes it, ``self.last`` whole; nothing for any other expression."""
    return node.id if isinstance(node, ast.Name) else (
        ast.unparse(node) if isinstance(node, ast.Attribute) else "")


def _reads(node: ast.AST, tainted: "set[str]") -> bool:
    """Does ``node`` read a caught exception for more than its class?"""
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in _SAFE_CALLS:
            return False
        name = _called(node)
        if name in ("format_exc", "exc_info") or (
                name == "exception" and not node.args and not node.keywords):
            return True                       # traceback.format_exc(), sys.exc_info(), task.exception()
        if any(k.arg == "return_exceptions" and not _is_off(k.value) for k in node.keywords):
            return True                       # asyncio.gather: some of what it returns is exceptions
    if _said(node) in tainted:
        return True
    return any(_reads(child, tainted) for child in ast.iter_child_nodes(node))


def _is_off(node: ast.AST) -> bool:
    """A literal ``False``, ``None`` or ``0``: a switch the source leaves off."""
    return isinstance(node, ast.Constant) and not node.value


def _bound(target: "ast.AST | None") -> "set[str]":
    """The names an assignment to ``target`` writes: ``self.last`` is one, ``self`` is not."""
    if isinstance(target, (ast.Name, ast.Attribute)):
        return {_said(target)}
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(_bound(t) for t in target.elts))
    return _bound(getattr(target, "value", None)) if target is not None else set()


def _targets(node: ast.AST) -> "set[str]":
    targets = getattr(node, "targets", None) or [getattr(node, "target", None)]
    return set().union(*(_bound(t) for t in targets))


def _arguments(function: ast.AST) -> "list[ast.arg]":
    args = function.args                                        # type: ignore[attr-defined]
    return [*args.posonlyargs, *args.args, *args.kwonlyargs,
            *(a for a in (args.vararg, args.kwarg) if a is not None)]


def _spread(nodes: "list[ast.AST]", found: "set[str]") -> "set[str]":
    """``found`` and every name made out of it: an assignment, or a container's method, carries it."""
    found = set(found)
    while True:                               # one may feed the next, so read until it settles
        before = len(found)
        for node in nodes:
            if isinstance(node, _Binding):
                value = getattr(node, "iter", None) or getattr(node, "value", None)
                if value is not None and _reads(value, found):
                    found |= _targets(node)
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in _KEEPERS
                    and any(_reads(a, found) for a in [*node.args, *node.keywords])):
                found |= _bound(node.func.value)
        if len(found) == before:
            return found


def _tainted(nodes: "list[ast.AST]") -> "set[str]":
    """The names of ``nodes`` that hold an exception, or something made out of one."""
    found = {n.name for n in nodes if isinstance(n, ast.ExceptHandler) and n.name}
    for node in nodes:
        if isinstance(node, _Function):
            for arg in _arguments(node):
                said = ast.unparse(arg.annotation) if arg.annotation else ""
                if arg.arg in _EXCEPTION_PARAMETERS or "Exception" in said or "Error" in said:
                    found.add(arg.arg)
    return _spread(nodes, found)


def _writes(func: ast.AST, writers: "set[str]", methods: "set[str]" = _METHODS) -> bool:
    """Is ``func`` something that writes what it is called with: one of ``methods``, of any object, or
    one of the names in ``writers``?"""
    if isinstance(func, ast.IfExp):
        return any(_writes(way, writers, methods) for way in (func.body, func.orelse))
    if isinstance(func, ast.Call) and func.args:                # getattr(log, "warning")(...)
        if _called(func) == "getattr" and len(func.args) > 1:
            name = func.args[1]
            return (name.value in methods if isinstance(name, ast.Constant)
                    else "log" in methods and "log" in ast.unparse(func.args[0]).lower())
        return _called(func) == "partial" and _writes(func.args[0], writers, methods)
    return _said(func) in writers or (isinstance(func, ast.Attribute) and func.attr in methods)


def _writers(nodes: "list[ast.AST]", found: "set[str]", methods: "set[str]" = _METHODS) -> "set[str]":
    """``found``, and every other name the source gives to one of ``methods`` or of ``found``:
    ``say = log.warning``, ``from traceback import print_exc as show``, a parameter's default."""
    found = set(found)
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module in ("logging", "traceback", "warnings"):
            found |= {a.asname or a.name for a in node.names if a.name in methods}
    while True:
        before = len(found)
        for node in nodes:
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                if node.value is not None and _writes(node.value, found, methods):
                    found |= _targets(node)
            elif isinstance(node, _Function):
                positional = [*node.args.posonlyargs, *node.args.args]
                defaults = [*zip(reversed(positional), reversed(node.args.defaults)),
                            *zip(node.args.kwonlyargs, node.args.kw_defaults)]
                found |= {a.arg for a, d in defaults if d is not None and _writes(d, found, methods)}
            elif isinstance(node, ast.ClassDef):                # a class's own name is read through it
                said = set().union(*(_targets(n) for n in node.body
                                     if isinstance(n, (ast.Assign, ast.AnnAssign))))
                found |= {f"{holder}.{name}" for name in said & found
                          for holder in ("self", "cls", node.name)}
        if len(found) == before:
            return found


class _Package:
    """What the modules of one package say together: which names write, and which functions write (or
    raise) an argument they are given, directly or by handing it to another one."""

    def __init__(self, sources: "list[str]") -> None:
        self.trees = [ast.parse(source) for source in sources]
        nodes = [node for tree in self.trees for node in ast.walk(tree)]
        self.writers = _writers(nodes, _BARE | _PRINTERS)
        self.printers = _writers(nodes, _PRINTERS, _PRINTERS)
        self.helpers: "dict[str, list[tuple[ast.AST, set[str]]]]" = {}
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.helpers.setdefault(node.name, []).append((node, set()))
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Lambda):
                for name in _targets(node):
                    self.helpers.setdefault(name.rpartition(".")[2], []).append((node.value, set()))
        bodies = [(function, written, list(ast.walk(function)))
                  for same in self.helpers.values() for function, written in same]
        spread = {(id(function), arg.arg): _spread(inside, {arg.arg})
                  for function, _, inside in bodies for arg in _arguments(function)}
        while True:                           # a helper may hand its argument to another helper
            before = sum(len(written) for _, written, _ in bodies)
            for function, written, inside in bodies:
                raised = _raised(inside)
                for arg in _arguments(function):
                    if arg.arg not in written and any(
                            self.carries(node, spread[id(function), arg.arg], raised)
                            for node in inside if isinstance(node, ast.Call)):
                        written.add(arg.arg)
            if sum(len(written) for _, written, _ in bodies) == before:
                break

    def is_sink(self, node: ast.AST) -> bool:
        """A call that writes a line (or is handed what will), or the building of an error."""
        if not isinstance(node, ast.Call) or _called(node) == "with_traceback":
            return False                      # with_traceback: the same exception, going on
        if _called(node).endswith(("Error", "Exception")):
            return True
        if _called(node) == "exception" and not node.args and not node.keywords:
            return False                      # task.exception() reads one, and writes nothing
        return any(_writes(f, self.writers) for f in [node.func, *node.args])

    def carries(self, node: ast.Call, tainted: "set[str]", raised: "set[int]") -> bool:
        """Does this call write, or put in an error, what ``tainted`` holds?"""
        if (self.is_sink(node) or (id(node) in raised and _called(node) != "with_traceback")) \
                and any(_reads(a, tainted) for a in [*node.args, *node.keywords]):
            return True
        return any(_reads(value, tainted) for function, written in self.helpers.get(_called(node), [])
                   for name, value in _handed(node, function)
                   if name in written or (name == "*" and written))

    def offences(self, tree: ast.Module) -> "list[str]":
        """``line: text`` of every call of ``tree`` that carries an exception's text."""
        functions = [n for n in ast.walk(tree) if isinstance(n, _Function)]
        outside = [n for n in tree.body if not isinstance(n, (*_Function, ast.ClassDef))]
        out: "dict[int, str]" = {}
        for scope in [*([f] for f in functions), outside]:
            nodes = [node for top in scope for node in ast.walk(top)]
            names, raised = _tainted(nodes), _raised(nodes)
            for node in nodes:
                if isinstance(node, ast.Call) and (
                        self._traced(node) or self.carries(node, names, raised)):
                    out[node.lineno] = f"{node.lineno}: {' '.join(ast.unparse(node).split())}"
        return [out[line] for line in sorted(out)]

    def _traced(self, node: ast.Call) -> bool:
        """A line that has the traceback written after it, whatever its arguments are."""
        return self.is_sink(node) and (
            _called(node) == "exception"
            or any(_writes(f, self.printers, _PRINTERS) for f in [node.func, *node.args])
            or any(k.arg in ("exc_info", "stack_info") and not _is_off(k.value)
                   for k in node.keywords))


def _raised(nodes: "list[ast.AST]") -> "set[int]":
    return {id(n.exc) for n in nodes if isinstance(n, ast.Raise)}


def _handed(call: ast.Call, function: ast.AST) -> "Iterator[tuple[str, ast.AST]]":
    """``(parameter, expression)`` of a call to ``function``; ``*`` where the source does not say."""
    args = function.args                                        # type: ignore[attr-defined]
    names = [a.arg for a in [*args.posonlyargs, *args.args]]
    if names[:1] in (["self"], ["cls"]):
        names = names[1:]
    rest = args.vararg.arg if args.vararg else "*"
    starred = False
    for at, value in enumerate(call.args):
        starred = starred or isinstance(value, ast.Starred)
        yield ("*" if starred else names[at] if at < len(names) else rest), value
    known = {a.arg for a in [*args.args, *args.kwonlyargs]}
    for keyword in call.keywords:
        other = args.kwarg.arg if args.kwarg else "*"
        yield (keyword.arg if keyword.arg in known else other) or "*", keyword.value


def _offences(source: str) -> "list[str]":
    """The offences of one module that is a package of its own."""
    package = _Package([source])
    return package.offences(package.trees[0])


def _modules() -> "list[Path]":
    return sorted(PKG.rglob("*.py"))


def _package() -> _Package:
    return _Package([path.read_text(encoding="utf-8") for path in _modules()])


def test_no_module_writes_an_exceptions_text():
    """No allow-list: a line that would need one is a line to write differently. ``SendResult`` is
    neither a line nor a raise: its ``error`` is the caller's, and `LOGGING.md` says what it holds."""
    package = _package()
    found = [f"{path.relative_to(PKG)}:{line}" for path, tree in zip(_modules(), package.trees)
             for line in package.offences(tree)]
    assert found == [], "name the exception's class (type(exc).__name__), never its text"


def test_the_reader_reads_the_package():
    """Control: a reader that found no module, or no log call, would pass over anything."""
    package = _package()
    nodes = [node for tree in package.trees for node in ast.walk(tree)]
    assert sum(package.is_sink(n) for n in nodes) >= 14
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
    'log.warning(msg="event=x error=%s" % exc)',
    'log.log(level=30, msg=str(exc))',
    'traceback.print_exc()',
    'traceback.print_exception(exc, file=out)',
    'sys.stderr.write(str(exc))',
    'say = log.warning; say("event=x error=%s", exc)',
    'say = log.warning if loud else log.info; say("event=x error=%s", exc)',
    'note = log; note.warning("event=x error=%s", exc)',
    'getattr(log, "warning")("event=x error=%s", exc)',
    'getattr(self._log, level)("event=x error=%s", exc)',
    'partial(log.warning, "event=x error=%s")(exc)',
    'loop.call_soon(log.warning, "event=x error=%s", exc)',
    'failed.append(exc); log.warning("event=x failed=%s", failed)',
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


@pytest.mark.parametrize("source", [
    "from logging import warning as say",
    "from warnings import warn as say",
    "say = print",
    "say = sys.stderr.write",
    "class Worker:\n    say = log.warning",
])
def test_the_reader_knows_a_writer_by_its_other_names(source):
    used = "self.say" if source.startswith("class") else "say"
    body = f"def f(self):\n    try:\n        work()\n    except OSError as exc:\n        {used}(str(exc))"
    assert len(_offences(f"{source}\n{body}")) == 1
    assert _offences(f"{source}\n{body.replace('str(exc)', 'type(exc).__name__')}") == []


def test_the_reader_knows_a_printer_and_a_default_by_their_other_names():
    handler = "    try:\n        work()\n    except OSError as exc:\n        "
    assert _offences(f"from traceback import print_exc as show\ndef f():\n{handler}show(file=out)")
    assert _offences(f"def f():\n{handler}loop.call_soon(traceback.print_exc)")
    assert _offences(f"def f(say=log.warning):\n{handler}say(exc)")


#: A function that writes, or raises, what it is given. The last one hands it to another.
HELPERS = {
    "a line": "def note(text):\n    log.warning('event=x error=%s', text)",
    "a line made first": "def note(text):\n    line = f'event=x error={text}'\n    log.warning(line)",
    "a lambda": "note = lambda text: log.warning('event=x error=%s', text)",
    "any number": "def note(*text):\n    log.warning('event=x error=%s', text)",
    "by name": "def note(*, text):\n    log.warning(msg=text)",
    "an error": "def note(text):\n    raise Refused(text)",
    "two steps": "def note(text):\n    last(text)\ndef last(said):\n    print(said)",
}


@pytest.mark.parametrize("name", sorted(HELPERS))
@pytest.mark.parametrize("handed", ["exc", "str(exc)", "*exc.args", "text=exc", "**{'text': exc}"])
def test_the_reader_follows_an_exception_into_a_helper(name, handed):
    """The helper reads no exception, and the call writes no line: the two together do."""
    source = f"{HELPERS[name]}\ntry:\n    work()\nexcept Exception as exc:\n    note(HANDED)"
    assert len(_offences(source.replace("HANDED", handed))) == 1
    assert _offences(source.replace("HANDED", "type(exc).__name__")) == []


def test_the_reader_follows_an_exception_into_a_method_and_leaves_a_clean_helper_alone():
    called = ("    def run(self):\n        try:\n            work()\n        except OSError as exc:\n"
              "            self.note({}, exc)\n")
    writes = "class W:\n    def note(self, what, failure):\n        log.info('event=x %s', what)\n"
    assert len(_offences((writes + called).format("exc"))) == 1
    assert _offences((writes + called).format("'work'")) == []       # `failure` is not written


@pytest.mark.parametrize("line, seen", [
    ('for r in results: log.warning("event=x error=%s", r)', 1),
    ('log.warning("event=x results=%s", results)', 1),
    ('log.warning("event=x errors=%s", [str(r) for r in results if isinstance(r, Exception)])', 1),
    ('for r in results: log.warning("event=x error=%s", type(r).__name__)', 0),
    ('log.info("event=x done=%d", len(results))', 0),
])
def test_the_reader_sees_the_exceptions_that_gather_returns(line, seen):
    source = ("async def f(jobs):\n    results = await asyncio.gather(*jobs, return_exceptions={})\n"
              f"    {line}")
    assert len(_offences(source.format("True"))) == seen
    assert _offences(source.format("False")) == [], "without the switch, gather raises"


@pytest.mark.parametrize("line", [
    'log.warning("event=x error=%s", type(exc).__name__)',
    'log.warning("event=x error=%s", type(exc.__cause__ or exc).__name__)',
    'result = SendResult(sent=False, error=str(exc))',
    'log.warning("event=x left=%s", isinstance(exc, OSError))',
    'log.warning("event=x key=%s", key)',
    'raise Refused(type(exc).__name__) from exc',
    'raise exc.with_traceback(None)',
    'self.last = exc; raise Refused(f"after {self.tries} tries")',
    'task.exception()',
    'log.warning(msg="event=x error=" + type(exc).__name__)',
    'say = log.warning; say("event=x error=%s", type(exc).__name__)',
    'say = log.warning; say(msg="event=x")',
    'sys.stderr.write("event=x")',
    'note(exc)',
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


@pytest.mark.parametrize("send", [
    lambda: send_plain_email(CONFIG, [SENTINEL], "S", "body"),
    lambda: send_html_email(CONFIG, [SENTINEL], "S", "body", "<p>body</p>"),
    lambda: send_email_with_ics(CONFIG, [SENTINEL], "S", "body", ICS),
], ids=["plain", "html", "ics"])
async def test_a_server_that_echoes_the_login_reaches_error_and_nothing_else(send, monkeypatch, caplog):
    """`error` is what the documentation says it is: the server's text, with the login in it."""
    login = base64.b64encode(f"\0{SENTINEL}\0{PASSWORD}".encode()).decode()

    class Echoes(FakeSMTP):
        def login(self, user, password):
            raise smtplib.SMTPAuthenticationError(535, f"5.7.8 refused: AUTH PLAIN {login}".encode())

    monkeypatch.setattr(smtp, "_SMTP", Echoes)
    with caplog.at_level(logging.DEBUG, logger="cogno_herald.smtp"):
        result = await send()
    assert login in result["error"]
    assert result["error_class"] == "SMTPAuthenticationError code=535"
    assert caplog.records and not any(login in repr(vars(r)) for r in caplog.records)
    assert _leaks(caplog.records) == []


@pytest.mark.parametrize("failure, said", [
    (smtplib.SMTPRecipientsRefused({SENTINEL: (550, SENTINEL.encode())}), "SMTPRecipientsRefused"),
    (smtplib.SMTPDataError(554, SENTINEL.encode()), "SMTPDataError code=554"),
    (smtplib.SMTPConnectError(-1, SENTINEL), "SMTPConnectError"),       # not a reply: no code to say
    (smtplib.SMTPDataError(SENTINEL, SENTINEL), "SMTPDataError"),       # type: ignore[arg-type]
    (smtplib.SMTPDataError(99, SENTINEL), "SMTPDataError"),
    (smtplib.SMTPDataError(100, SENTINEL), "SMTPDataError code=100"),
    (smtplib.SMTPDataError(599, SENTINEL), "SMTPDataError code=599"),
    (smtplib.SMTPDataError(600, SENTINEL), "SMTPDataError"),
    (TimeoutError(SENTINEL), "TimeoutError"),
])
async def test_error_class_is_the_class_and_the_code_and_never_a_text(failure, said, monkeypatch):
    def refuse(*args, **kwargs):
        raise failure

    monkeypatch.setattr(smtp, "_SMTP", refuse)
    result = await send_plain_email(CONFIG, [SENTINEL], "S", "body")
    assert result["error"] == str(failure) and result["error_class"] == said


async def test_error_class_of_a_failed_connect_is_the_sockets_own(monkeypatch):
    def refuse(address, timeout, source_address):
        raise ConnectionRefusedError(111, f"refused for {SENTINEL}")

    monkeypatch.setattr(smtp, "_SMTP", _REAL_SMTP)
    monkeypatch.setattr(smtp.socket, "create_connection", refuse)
    monkeypatch.setattr(smtp.socket, "getfqdn", lambda name="": "sender.example")
    result = await send_plain_email(CONFIG, [SENTINEL], "S", "body")
    assert result == {"sent": False, "error": "ConnectionRefusedError",
                      "error_class": "ConnectionRefusedError"}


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
