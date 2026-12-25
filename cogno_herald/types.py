"""
cogno_herald.types — light typed shapes for SMTP config and send results.

Kept dict-compatible (``TypedDict``) so a host can hand a plain mapping loaded
from its own config (YAML/JSON/DB/.env) without constructing a model.
"""

from __future__ import annotations

from typing import List, TypedDict


class SmtpConfig(TypedDict, total=False):
    """SMTP connection details. ``host`` is the only hard-required key."""

    host: str
    port: int
    user: str
    password: str
    from_email: str
    from_name: str
    use_tls: bool
    tls_ca_file: str    # trust a private CA (internal relay) instead of the system store
    tls_verify: bool    # default True; False = encrypt without verifying (last resort)


class SendResult(TypedDict, total=False):
    """Result of a send attempt. ``sent`` is always present; a failed one has both of the last two.

    ``error`` is the exception's text, and the SERVER writes part of it: it can quote a recipient, and
    a server that echoes the login it refused puts the user name and the password in it (in base64,
    which is not a protection). Never log it, show it or hand it to a model.

    ``error_class`` says what went wrong and is safe in all three places: the exception's class name,
    and the reply's code when an SMTP reply is what failed (``SMTPAuthenticationError code=535``)."""

    sent: bool
    recipients: List[str]
    error: str
    error_class: str
