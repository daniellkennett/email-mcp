"""Inbox access over IMAP: list folders, search, read, flag read/unread, scan for bounces.

Everything except set_seen opens folders read-only (EXAMINE) and fetches with BODY.PEEK, so
reading never marks a message as seen. Nothing here moves or deletes mail, and nothing here
writes the suppression list: scan_bounces only returns candidates for the operator to confirm.

Search values from the model are never spliced into a raw IMAP command. Each one is checked
for control characters and quoted, or sent as a literal when it is not ASCII.
"""

import base64
import datetime
import email
import imaplib
import re
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from email.message import EmailMessage, Message
from email.parser import BytesHeaderParser
from email.policy import default as default_policy
from email.utils import getaddresses, parseaddr

from email_mcp.config import ConfigError, Settings
from email_mcp.contacts import load_suppressions, valid_email
from email_mcp.templates import html_to_text
from email_mcp.tls import tls_context

IMAP_TIMEOUT_SECONDS = 30
SUMMARY_HEADERS = "FROM TO SUBJECT DATE MESSAGE-ID LIST-UNSUBSCRIBE CONTENT-TYPE"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
FETCH_START_RE = re.compile(rb"^\d+ \(")
UID_RE = re.compile(rb"\bUID (\d+)")
FLAGS_RE = re.compile(rb"\bFLAGS \(([^)]*)\)")
SIZE_RE = re.compile(rb"\bRFC822\.SIZE (\d+)")
LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\) (?P<delim>"(?:[^"\\]|\\.)*"|NIL) ?(?P<name>.*)$')
STATUS_CODE_RE = re.compile(r"\b([245])\.(\d{1,3})\.(\d{1,3})\b")
ADDRESS_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
BOUNCE_SENDER_RE = re.compile(r"^(mailer-daemon|postmaster|mail-daemon|mailerdaemon)@", re.I)
OPT_OUT_RE = re.compile(
    r"\b(unsubscribe|unsub|remove me|take me off|opt[\s-]?out|stop (?:sending|emailing)"
    r"|no more emails?|do not (?:email|contact)|don'?t (?:email|contact))\b|^\s*stop\s*[.!]*\s*$",
    re.I | re.M,
)
REPLY_CUTOFF_RE = re.compile(
    r"^(>|On .+wrote:|-{2,}\s*Original Message|From:\s|Sent from my |_{5,})", re.I
)
REPLY_PREFIX_RE = re.compile(r"^\s*((re|aw|fw|fwd|wg)\s*:\s*)+", re.I)
OPENING_LINES = 6
EVIDENCE_CHARS = 240


class InboxError(Exception):
    """The IMAP server refused a command, or the connection failed."""


class MessageNotFound(Exception):
    """No message with that UID exists in the folder."""


# ---------------------------------------------------------------------------
# Encoding helpers
# ---------------------------------------------------------------------------


def encode_folder(name: str) -> str:
    """Encode a folder name as IMAP modified UTF-7 (RFC 3501 section 5.1.3)."""
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            raw = "".join(pending).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",")
                       + "-")
            pending.clear()

    for char in name:
        if 0x20 <= ord(char) <= 0x7E:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    return "".join(out)


def decode_folder(raw: str) -> str:
    """Decode an IMAP modified UTF-7 folder name for display."""
    def replace(match: re.Match[str]) -> str:
        body = match.group(1)
        if not body:
            return "&"
        padded = body.replace(",", "/") + "=" * (-len(body) % 4)
        try:
            return base64.b64decode(padded).decode("utf-16-be")
        except (ValueError, UnicodeDecodeError):
            return match.group(0)

    return re.sub(r"&([A-Za-z0-9+,]*)-", replace, raw)


def quote(value: str) -> str:
    """Quote an ASCII value as an IMAP quoted string. Rejects CR, LF and NUL."""
    if any(char in value for char in "\r\n\0"):
        raise ValueError("Search values and folder names may not contain line breaks.")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def quoted_folder(name: str) -> str:
    """The folder argument for SELECT/EXAMINE/SEARCH: encoded and quoted."""
    name = name.strip() or "INBOX"
    return quote(encode_folder(name))


def imap_date(value: str) -> str:
    """'2026-12-01' -> '01-Dec-2026', the date form IMAP SEARCH expects."""
    try:
        day = datetime.date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"Dates must be YYYY-MM-DD, got {value!r}.") from exc
    return f"{day.day:02d}-{MONTHS[day.month - 1]}-{day.year}"


@dataclass(frozen=True)
class SearchQuery:
    """Typed search filters. Empty strings mean "no filter"."""

    unread_only: bool = False
    from_addr: str = ""
    to_addr: str = ""
    subject: str = ""
    text: str = ""
    since: str = ""
    before: str = ""


def build_criteria(query: SearchQuery) -> tuple[list[str], bytes | None]:
    """Turn a SearchQuery into IMAP SEARCH arguments.

    Returns (args, literal). ASCII values are quoted inline. imaplib can send only one
    literal per command, so at most one non-ASCII value is allowed; it goes last, with
    CHARSET UTF-8 placed first.
    """
    args: list[str] = []
    literal: bytes | None = None
    literal_key: str | None = None
    if query.unread_only:
        args.append("UNSEEN")
    if query.since.strip():
        args += ["SINCE", imap_date(query.since)]
    if query.before.strip():
        args += ["BEFORE", imap_date(query.before)]
    for key, value in (("FROM", query.from_addr), ("TO", query.to_addr),
                       ("SUBJECT", query.subject), ("TEXT", query.text)):
        value = value.strip()
        if not value:
            continue
        if value.isascii():
            args += [key, quote(value)]
            continue
        if literal is not None:
            raise ValueError(
                "Only one search field may contain non-ASCII characters (accents, emoji, "
                "non-Latin script). Search on one of them and narrow with the others."
            )
        if any(char in value for char in "\r\n\0"):
            raise ValueError("Search values may not contain line breaks.")
        literal, literal_key = value.encode("utf-8"), key
    if literal_key is not None:
        args = ["CHARSET", "UTF-8", *args, literal_key]
    if not args:
        args = ["ALL"]
    return args, literal


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


def check(response: tuple[str, list], action: str) -> list:
    """Raise InboxError unless an imaplib response is OK; return its data."""
    status, data = response
    if status != "OK":
        detail = b" ".join(item for item in data if isinstance(item, bytes)).decode(
            "utf-8", "replace")
        raise InboxError(f"IMAP {action} failed: {detail or status}")
    return data


def open_imap(settings: Settings) -> imaplib.IMAP4_SSL:
    """Connect over implicit TLS and log in."""
    if not settings.imap_host:
        raise ConfigError(
            "Inbox access is not configured: set IMAP_HOST (for Ionos, imap.ionos.com) in the "
            "\"env\" block of the email-marketing entry in your Claude config. IMAP_USER and "
            "IMAP_PASSWORD default to the SMTP login."
        )
    if not (settings.imap_user and settings.imap_password):
        raise ConfigError("Inbox access needs IMAP_USER and IMAP_PASSWORD (or the SMTP login).")
    try:
        client = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port,
                                   ssl_context=tls_context(settings),
                                   timeout=IMAP_TIMEOUT_SECONDS)
    except OSError as exc:
        raise InboxError(
            f"Could not connect to {settings.imap_host}:{settings.imap_port}: {exc}") from exc
    try:
        client.login(settings.imap_user, settings.imap_password)
    except imaplib.IMAP4.error as exc:
        with suppress(Exception):
            client.shutdown()
        raise InboxError(f"IMAP login failed for {settings.imap_user}: {exc}") from exc
    return client


@contextmanager
def mailbox(settings: Settings) -> Iterator[imaplib.IMAP4_SSL]:
    """Open an authenticated IMAP session and always log out afterwards."""
    client = open_imap(settings)
    try:
        yield client
    finally:
        with suppress(Exception):
            client.logout()


def select(client: imaplib.IMAP4, folder: str, *, readonly: bool) -> None:
    """SELECT (read-write) or EXAMINE (read-only) a folder."""
    try:
        check(client.select(quoted_folder(folder), readonly=readonly), f"open folder {folder!r}")
    except InboxError as exc:
        raise InboxError(f"{exc}. Call list_folders to see the valid folder names.") from exc


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


@dataclass
class FetchedItem:
    uid: int
    flags: list[str]
    size: int | None
    payload: bytes


def parse_fetch(data: list) -> list[FetchedItem]:
    """Parse imaplib FETCH output into items.

    imaplib returns a tuple (metadata, literal) per message, sometimes followed by a bytes
    element holding metadata the server sent after the literal (e.g. b' FLAGS (\\Seen))').
    """
    items: list[FetchedItem] = []
    meta: bytes | None = None
    payload = b""

    def finish() -> None:
        if meta is None:
            return
        uid_match = UID_RE.search(meta)
        if uid_match is None:
            return
        flags_match = FLAGS_RE.search(meta)
        size_match = SIZE_RE.search(meta)
        flags = flags_match.group(1).decode("ascii", "replace").split() if flags_match else []
        items.append(FetchedItem(int(uid_match.group(1)), flags,
                                 int(size_match.group(1)) if size_match else None, payload))

    for element in data:
        if isinstance(element, tuple):
            finish()
            meta, payload = element[0], element[1]
        elif isinstance(element, bytes) and FETCH_START_RE.match(element):
            # A whole response with no literal, e.g. b'7 (UID 12 FLAGS (\\Seen))'.
            finish()
            meta, payload = element, b""
        elif isinstance(element, bytes) and meta is not None:
            meta += element
    finish()
    return items


def header_text(message: Message, name: str) -> str:
    """A decoded header value, or '' when absent or unparseable."""
    try:
        value = message.get(name)
    except Exception:  # malformed header: email.policy.default raises on some defects
        return ""
    return str(value).strip() if value is not None else ""


def summarize_headers(item: FetchedItem) -> dict:
    headers = BytesHeaderParser(policy=default_policy).parsebytes(item.payload)
    return {
        "uid": str(item.uid),
        "from": header_text(headers, "From"),
        "to": header_text(headers, "To"),
        "subject": header_text(headers, "Subject"),
        "date": header_text(headers, "Date"),
        "seen": "\\Seen" in item.flags,
        "size_bytes": item.size,
    }


def part_text(part: Message) -> str:
    """Decoded text of a MIME part, tolerating unknown or wrong charsets."""
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
    except (LookupError, KeyError, ValueError, AssertionError):
        pass
    raw = part.get_payload(decode=True) or b""
    return raw.decode(part.get_content_charset() or "utf-8", "replace") if isinstance(
        raw, bytes) else str(raw)


def body_text(message: EmailMessage) -> tuple[str, str]:
    """Return (text, source) for the readable body: plain text first, then HTML."""
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return "", "none"
    text = part_text(part)
    if part.get_content_subtype() == "html":
        return html_to_text(text), "html"
    return text, "plain"


def attachments(message: EmailMessage) -> list[dict]:
    found: list[dict] = []
    for part in message.iter_attachments():
        raw = part.get_payload(decode=True)
        found.append({
            "filename": part.get_filename() or "",
            "content_type": part.get_content_type(),
            "size_bytes": len(raw) if isinstance(raw, bytes) else None,
        })
    return found


def parse_list_line(line: bytes | tuple) -> dict | None:
    """Parse one LIST response line into {name, display_name, flags}."""
    literal_name: bytes | None = None
    if isinstance(line, tuple):
        line, literal_name = line[0], line[1]
    if not isinstance(line, bytes):
        return None
    match = LIST_RE.match(line.strip())
    if match is None:
        return None
    raw = literal_name if literal_name is not None else match.group("name").strip()
    name = raw.decode("utf-8", "replace")
    if name.startswith('"') and name.endswith('"') and len(name) >= 2:
        name = re.sub(r'\\(.)', r"\1", name[1:-1])
    flags = match.group("flags").decode("ascii", "replace").split()
    return {"name": decode_folder(name), "flags": flags,
            "selectable": "\\Noselect" not in flags and "\\NonExistent" not in flags}


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def list_folders(settings: Settings) -> list[dict]:
    """All folders, with special-use flags such as \\Sent, \\Junk, \\Trash."""
    with mailbox(settings) as client:
        data = check(client.list(), "list folders")
    folders = [entry for entry in (parse_list_line(line) for line in data if line) if entry]
    return sorted(folders, key=lambda entry: (entry["name"].upper() != "INBOX", entry["name"]))


def search_uids(client: imaplib.IMAP4, query: SearchQuery) -> list[int]:
    """UIDs matching the query in the selected folder, newest (highest UID) first."""
    args, literal = build_criteria(query)
    if literal is not None:
        client.literal = literal
    data = check(client.uid("SEARCH", *args), "search")
    uids = {int(token) for chunk in data if chunk for token in chunk.split()}
    return sorted(uids, reverse=True)


def fetch(client: imaplib.IMAP4, uids: list[int], parts: str) -> dict[int, FetchedItem]:
    if not uids:
        return {}
    data = check(client.uid("FETCH", ",".join(str(uid) for uid in uids), parts), "fetch")
    return {item.uid: item for item in parse_fetch(data)}


def search(settings: Settings, folder: str, query: SearchQuery, limit: int) -> dict:
    """Header summaries of the newest `limit` matches. Read-only."""
    with mailbox(settings) as client:
        select(client, folder, readonly=True)
        uids = search_uids(client, query)
        page = uids[:limit]
        fetched = fetch(client, page,
                        f"(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({SUMMARY_HEADERS})])")
    return {
        "folder": folder,
        "total_matches": len(uids),
        "returned": len([uid for uid in page if uid in fetched]),
        "messages": [summarize_headers(fetched[uid]) for uid in page if uid in fetched],
    }


def parse_uid(uid: str | int) -> int:
    text = str(uid).strip()
    if not text.isdigit() or int(text) < 1:
        raise ValueError(f"A message UID is a positive whole number, got {uid!r}.")
    return int(text)


def fetch_message(client: imaplib.IMAP4, uid: int) -> tuple[EmailMessage, FetchedItem]:
    fetched = fetch(client, [uid], "(UID FLAGS RFC822.SIZE BODY.PEEK[])")
    item = fetched.get(uid)
    if item is None:
        raise MessageNotFound(f"No message with UID {uid} in this folder.")
    message = email.message_from_bytes(item.payload, policy=default_policy)
    return message, item  # type: ignore[return-value]


def read_message(settings: Settings, folder: str, uid: str | int, max_chars: int) -> dict:
    """Headers, readable body (truncated) and attachment metadata. Never marks as seen."""
    number = parse_uid(uid)
    with mailbox(settings) as client:
        select(client, folder, readonly=True)
        message, item = fetch_message(client, number)
    text, source = body_text(message)
    text = text.strip()
    return {
        "folder": folder,
        "uid": str(number),
        "from": header_text(message, "From"),
        "to": header_text(message, "To"),
        "cc": header_text(message, "Cc"),
        "reply_to": header_text(message, "Reply-To"),
        "subject": header_text(message, "Subject"),
        "date": header_text(message, "Date"),
        "message_id": header_text(message, "Message-ID"),
        "seen": "\\Seen" in item.flags,
        "body_source": source,
        "body": text[:max_chars],
        "body_chars": len(text),
        "body_truncated": len(text) > max_chars,
        "attachments": attachments(message),
    }


def set_seen(settings: Settings, folder: str, uids: list[str | int], seen: bool) -> dict:
    """Add or remove the \\Seen flag. The only write this module makes."""
    numbers = sorted({parse_uid(uid) for uid in uids})
    if not numbers:
        raise ValueError("Pass at least one message UID.")
    with mailbox(settings) as client:
        select(client, folder, readonly=False)
        check(client.uid("STORE", ",".join(str(n) for n in numbers),
                         "+FLAGS.SILENT" if seen else "-FLAGS.SILENT", "(\\Seen)"), "set flags")
        # Re-read the flags rather than trusting the STORE reply: servers omit messages
        # whose flag was already in the requested state, and UIDs that do not exist.
        after = fetch(client, numbers, "(UID FLAGS)")
    confirmed = [n for n in numbers if n in after and ("\\Seen" in after[n].flags) == seen]
    return {
        "folder": folder,
        "marked": "read" if seen else "unread",
        "confirmed": [str(n) for n in confirmed],
        "not_found": [str(n) for n in numbers if n not in after],
        "not_changed": [str(n) for n in numbers if n in after and n not in confirmed],
    }


# ---------------------------------------------------------------------------
# Bounce and opt-out scan
# ---------------------------------------------------------------------------


def bounce_class(status: str | None) -> str:
    if status and status.startswith("5."):
        return "hard_bounce"
    if status and status.startswith("4."):
        return "soft_bounce"
    return "bounce"


def clean_address(raw: str) -> str | None:
    """'rfc822; User@Example.com' -> 'user@example.com', or None if not an address."""
    value = raw.split(";", 1)[-1].strip().strip("<>").lower()
    return value if valid_email(value) else None


def is_bounce(message: Message) -> bool:
    if message.get_content_type() == "multipart/report":
        return True
    sender = parseaddr(header_text(message, "From"))[1]
    return bool(BOUNCE_SENDER_RE.match(sender))


def dsn_recipients(message: EmailMessage) -> list[tuple[str, str | None, str]]:
    """(address, status, diagnostic) for each failed recipient in a bounce."""
    found: list[tuple[str, str | None, str]] = []
    for part in message.walk():
        if part.get_content_type() != "message/delivery-status":
            continue
        blocks = part.get_payload()
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, Message):
                continue
            action = header_text(block, "Action").lower()
            if action and action not in {"failed", "delayed"}:
                continue
            address = clean_address(header_text(block, "Final-Recipient")
                                    or header_text(block, "Original-Recipient"))
            if address:
                status = header_text(block, "Status") or None
                found.append((address, status, header_text(block, "Diagnostic-Code")))
    if found:
        return found
    # No machine-readable report (older or non-standard MTAs): use X-Failed-Recipients,
    # then fall back to addresses in the human-readable text.
    text, _ = body_text(message)
    code = STATUS_CODE_RE.search(text)
    status = code.group(0) if code else None
    failed = header_text(message, "X-Failed-Recipients")
    candidates = [address for _, address in getaddresses([failed])] if failed else \
        ADDRESS_RE.findall(text)
    for raw in candidates:
        address = clean_address(raw)
        if address and not BOUNCE_SENDER_RE.match(address):
            found.append((address, status, ""))
    return found


def opening_lines(text: str) -> str:
    """The reply's own words: lines before the quoted original, first few only."""
    kept: list[str] = []
    for line in text.splitlines():
        if REPLY_CUTOFF_RE.match(line.strip()):
            break
        if line.strip():
            kept.append(line.strip())
        if len(kept) >= OPENING_LINES:
            break
    return "\n".join(kept)


def opt_out_evidence(message: EmailMessage) -> str | None:
    """Matching text if this reads like a request to stop receiving mail, else None."""
    if header_text(message, "List-Unsubscribe"):
        return None  # someone else's newsletter, not a reply from a recipient
    subject = REPLY_PREFIX_RE.sub("", header_text(message, "Subject"))
    if OPT_OUT_RE.search(subject):
        return f"Subject: {subject}"
    text, _ = body_text(message)
    opening = opening_lines(text)
    if OPT_OUT_RE.search(opening):
        return opening
    return None


def scan_bounces(settings: Settings, folder: str, since: str, limit: int) -> dict:
    """Find bounce notices and opt-out replies. Returns candidates; writes nothing."""
    since_query = SearchQuery(since=since)
    own = {settings.from_email.lower(), (settings.imap_user or "").lower(),
           (settings.reply_to or "").lower()}
    with mailbox(settings) as client:
        select(client, folder, readonly=True)
        uids: set[int] = set()
        for key, value in (("FROM", "mailer-daemon"), ("FROM", "postmaster"),
                           ("HEADER Content-Type", "delivery-status"),
                           ("SUBJECT", "unsubscribe"), ("SUBJECT", "remove"),
                           ("SUBJECT", "opt out"), ("SUBJECT", "stop"), ("SUBJECT", "Re:")):
            args, _ = build_criteria(since_query)
            args = [arg for arg in args if arg != "ALL"]
            data = check(client.uid("SEARCH", *args, *key.split(), quote(value)), "search")
            uids.update(int(token) for chunk in data if chunk for token in chunk.split())
        newest = sorted(uids, reverse=True)[:limit]
        fetched = fetch(client, newest, "(UID FLAGS RFC822.SIZE BODY.PEEK[])")

    suppressed = load_suppressions(settings)
    candidates: dict[str, dict] = {}
    severity = {"hard_bounce": 3, "opt_out_reply": 3, "bounce": 2, "soft_bounce": 1}

    def offer(address: str, kind: str, item: FetchedItem, message: Message, status: str | None,
              evidence: str) -> None:
        if address in own:
            return
        entry = {
            "email": address,
            "kind": kind,
            "status": status,
            "uid": str(item.uid),
            "date": header_text(message, "Date"),
            "subject": header_text(message, "Subject"),
            "evidence": evidence[:EVIDENCE_CHARS],
            "already_suppressed": address in suppressed,
        }
        current = candidates.get(address)
        if current is None or severity[kind] > severity[current["kind"]]:
            candidates[address] = entry

    for uid in newest:
        item = fetched.get(uid)
        if item is None:
            continue
        message = email.message_from_bytes(item.payload, policy=default_policy)
        if is_bounce(message):
            for address, status, diagnostic in dsn_recipients(message):  # type: ignore[arg-type]
                offer(address, bounce_class(status), item, message, status,
                      diagnostic or header_text(message, "Subject"))
            continue
        evidence = opt_out_evidence(message)  # type: ignore[arg-type]
        if evidence:
            sender = clean_address(parseaddr(header_text(message, "Reply-To")
                                             or header_text(message, "From"))[1])
            if sender:
                offer(sender, "opt_out_reply", item, message, None, evidence)

    ordered = sorted(candidates.values(), key=lambda entry: (-severity[entry["kind"]],
                                                             entry["email"]))
    return {
        "folder": folder,
        "messages_scanned": len(fetched),
        "more_available": len(uids) > limit,
        "candidates": ordered,
        "suggested_suppressions": [entry["email"] for entry in ordered
                                   if entry["kind"] in {"hard_bounce", "opt_out_reply"}
                                   and not entry["already_suppressed"]],
    }
