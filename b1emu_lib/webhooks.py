"""Company-scoped webhook delivery for the local FP 2602 profile."""

import ipaddress
import json
import math
import re
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
from secrets import token_urlsafe
from socket import SHUT_RDWR
from threading import Event, Thread, Timer
from time import monotonic, time
from urllib.parse import quote, urlsplit
from uuid import uuid4

from .query import apply_query
from .state import StateError, _fields, _invalid, _missing, _required_text


SCHEMA = """
CREATE TABLE IF NOT EXISTS webhook_enabled (
    company TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS webhook_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    webhook_id TEXT NOT NULL,
    url TEXT NOT NULL,
    handshake TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'Active',
    cursor INTEGER NOT NULL,
    replaying INTEGER NOT NULL DEFAULT 0,
    UNIQUE (company, webhook_id),
    UNIQUE (company, url)
);

CREATE TABLE IF NOT EXISTS webhook_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    event_id TEXT NOT NULL,
    card_code TEXT NOT NULL,
    created REAL NOT NULL,
    UNIQUE (company, event_id)
);

CREATE INDEX IF NOT EXISTS webhook_event_company_sequence ON webhook_events (company, sequence);
CREATE INDEX IF NOT EXISTS webhook_event_age ON webhook_events (created);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    event INTEGER NOT NULL REFERENCES webhook_events(sequence) ON DELETE CASCADE,
    subscription INTEGER NOT NULL,
    status TEXT NOT NULL,
    replay INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL NOT NULL DEFAULT 0,
    claim TEXT,
    claim_until REAL,
    PRIMARY KEY (event, subscription)
);

CREATE INDEX IF NOT EXISTS webhook_pending_by_subscription
    ON webhook_deliveries (subscription, event) WHERE status = 'New';
"""

METADATA_TYPES = """
      <ComplexType Name="EventSubscriptionEvent">
        <Property Name="BusinessObject" Type="Edm.String"/>
        <Property Name="TransactionType" Type="Edm.String"/>
      </ComplexType>
      <ComplexType Name="EventCatalogItem">
        <Property Name="BusinessObject" Type="Edm.String"/>
        <Property Name="ObjectType" Type="Edm.String"/>
        <Property Name="TransactionTypes" Type="Edm.String"/>
      </ComplexType>
      <ComplexType Name="EventCatagory">
        <Property Name="Version" Type="Edm.String"/>
        <Property Name="Description" Type="Edm.String"/>
        <Property Name="value" Type="Collection(SAPB1.EventCatalogItem)"/>
      </ComplexType>
      <ComplexType Name="WebhookAdminInfo">
        <Property Name="EnableWebhook" Type="SAPB1.BoYesNoEnum"/>
      </ComplexType>
      <EntityType Name="EventSubscription">
        <Key><PropertyRef Name="WebhookID"/></Key>
        <Property Name="WebhookID" Type="Edm.String" Nullable="false"/>
        <Property Name="WebhookURL" Type="Edm.String"/>
        <Property Name="AuthenticationType" Type="Edm.String"/>
        <Property Name="Handshake" Type="SAPB1.BoYesNoEnum"/>
        <Property Name="EventCollection" Type="Collection(SAPB1.EventSubscriptionEvent)"/>
        <Property Name="State" Type="Edm.String"/>
        <Property Name="WorkMode" Type="Edm.String"/>
      </EntityType>
      <EntityType Name="EventNotification">
        <Key><PropertyRef Name="EventID"/></Key>
        <Property Name="EventID" Type="Edm.String" Nullable="false"/>
        <Property Name="SourceDB" Type="Edm.String"/>
        <Property Name="BusinessObject" Type="Edm.String"/>
        <Property Name="Operation" Type="Edm.String"/>
        <Property Name="Status" Type="Edm.String"/>
        <Property Name="ReplayState" Type="Edm.String"/>
        <Property Name="FieldNames" Type="Edm.String"/>
        <Property Name="FieldValues" Type="Edm.String"/>
        <Property Name="CreateDate" Type="Edm.DateTimeOffset"/>
        <Property Name="CreateTime" Type="Edm.String"/>
      </EntityType>
      <Function Name="CompanyService_GetAdminInfo">
        <ReturnType Type="SAPB1.WebhookAdminInfo"/>
      </Function>
      <Action Name="CompanyService_UpdateAdminInfo">
        <Parameter Name="AdminInfo" Type="SAPB1.WebhookAdminInfo"/>
      </Action>
      <Function Name="EventSubscriptionsService_GetEventCatalog">
        <ReturnType Type="SAPB1.EventCatagory"/>
      </Function>
      <Action Name="Handshake" IsBound="true">
        <Parameter Name="EventSubscriptionParams" Type="SAPB1.EventSubscription"/>
      </Action>
      <Action Name="Replay" IsBound="true">
        <Parameter Name="EventSubscriptionParams" Type="SAPB1.EventSubscription"/>
      </Action>
      <Action Name="Resume" IsBound="true">
        <Parameter Name="EventSubscriptionParams" Type="SAPB1.EventSubscription"/>
      </Action>
"""

METADATA_CONTAINER = """
        <EntitySet Name="EventSubscriptions" EntityType="SAPB1.EventSubscription"/>
        <EntitySet Name="EventNotifications" EntityType="SAPB1.EventNotification"/>
        <FunctionImport Name="CompanyService_GetAdminInfo" Function="SAPB1.CompanyService_GetAdminInfo"/>
        <ActionImport Name="CompanyService_UpdateAdminInfo" Action="SAPB1.CompanyService_UpdateAdminInfo"/>
        <FunctionImport Name="EventSubscriptionsService_GetEventCatalog" Function="SAPB1.EventSubscriptionsService_GetEventCatalog"/>
"""

_EVENT = {"BusinessObject": "BusinessPartners", "TransactionType": "Created"}
_SUBSCRIPTION_FIELDS = {
    "WebhookID": "string", "WebhookURL": "string", "AuthenticationType": "string",
    "Handshake": "yes_no", "EventCollection": "collection", "State": "string", "WorkMode": "string",
}
_NOTIFICATION_FIELDS = dict.fromkeys(
    ("EventID", "SourceDB", "BusinessObject", "Operation", "Status", "ReplayState", "FieldNames",
     "FieldValues", "CreateDate", "CreateTime"),
    "string",
)
_ADMIN_ROUTES = {"CompanyService_GetAdminInfo", "CompanyService_UpdateAdminInfo"}
_CATALOG = "EventSubscriptionsService_GetEventCatalog"
_ACTIONS = {"Handshake", "Replay", "Resume"}
_TOKEN_HEADER = "X-B1-Webhook-Token"
_LOOPBACK_AUTHORITY = re.compile(r"(?:[0-9.]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?")


def _enabled(db, company):
    return db.execute("SELECT 1 FROM webhook_enabled WHERE company = ?", (company,)).fetchone() is not None


def _require_enabled(db, company):
    if not _enabled(db, company):
        raise StateError(403, "WEBHOOK_DISABLED", "Webhooks are disabled for this company.")


def record_event(db, company, card_code):
    """Capture the event and delivery rows inside the caller's write transaction."""
    if not _enabled(db, company):
        return
    sequence = db.execute(
        "INSERT INTO webhook_events (company, event_id, card_code, created) VALUES (?, ?, ?, ?)",
        (company, str(uuid4()), card_code, time()),
    ).lastrowid
    db.execute(
        """INSERT INTO webhook_deliveries (event, subscription, status)
           SELECT ?, id, CASE WHEN state = 'Inactive' THEN 'Failed' ELSE 'New' END
           FROM webhook_subscriptions WHERE company = ?""",
        (sequence, company),
    )


def _utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="milliseconds")[:-6] + "Z"


def _callback_target(url):
    try:
        if (not isinstance(url, str) or not re.fullmatch(r"[!-~]+", url)
                or "#" in url or "\\" in url or re.search(r"%(?![0-9a-fA-F]{2})", url)):
            raise ValueError
        destination = urlsplit(url)
        address = ipaddress.ip_address(destination.hostname or "")
        if (destination.scheme != "http" or not address.is_loopback or destination.port == 0
                or not _LOOPBACK_AUTHORITY.fullmatch(destination.netloc)):
            raise ValueError
        target = destination.path or "/"
        if destination.query:
            target += "?" + destination.query
        return str(address), destination.port or 80, target
    except ValueError:
        raise _invalid("WebhookURL must be HTTP on a literal loopback IP address.") from None


def _abort(socket):
    try:
        socket.shutdown(SHUT_RDWR)
    except OSError:
        pass


def _callback(url, timeout, *, challenge=None, body=None):
    host, port, target = _callback_target(url)
    connection = HTTPConnection(host, port, timeout=timeout)
    deadline = None
    try:
        started = monotonic()
        connection.connect()
        # The socket timeout applies to each read. Bound the whole exchange as well.
        deadline = Timer(max(0, timeout - (monotonic() - started)), _abort, (connection.sock,))
        deadline.daemon = True
        deadline.start()
        if challenge is not None:
            connection.request("GET", target, headers={_TOKEN_HEADER: challenge})
        else:
            connection.request(
                "POST", target, body=body, headers={"Content-Type": "application/cloudevents-batch+json"},
            )
        with connection.getresponse() as response:
            if challenge is None:
                return response.status
            if response.status != 200:
                return False
            reply = response.read(4097)
            return len(reply) <= 4096 and json.loads(reply) == {"Challenge": challenge}
    except (OSError, HTTPException, ValueError, RecursionError):
        return False if challenge is not None else None
    finally:
        if deadline is not None:
            deadline.cancel()
        connection.close()


class Messenger:
    """Retry and expire queued events while the events profile is running."""

    def __init__(self, store, *, retry_seconds=2, retry_count=3, timeout_seconds=10, ttl_seconds=86400,
                 retention_seconds=2592000):
        durations = (retry_seconds, timeout_seconds, ttl_seconds, retention_seconds)
        if any(not math.isfinite(seconds) for seconds in durations) or not (
            retry_seconds >= 0 and timeout_seconds > 0 and 0 < ttl_seconds <= retention_seconds
        ) or type(retry_count) is not int or retry_count < 0:
            raise ValueError("Invalid webhook retry, timeout, TTL or retention settings")
        self.store = store
        self.retry_seconds = retry_seconds
        self.retry_count = retry_count
        self.timeout_seconds = timeout_seconds
        self.ttl_seconds = ttl_seconds
        self.retention_seconds = retention_seconds
        self._stop = Event()
        self._wake = Event()
        self._thread = Thread(target=self._run, name="webhook-messenger", daemon=True)

    def start(self):
        self._thread.start()

    def close(self):
        self._stop.set()
        self._wake.set()
        if self._thread.ident is not None:
            self._thread.join()

    def wake(self):
        self._wake.set()

    def handshake(self, url):
        if not _callback(url, self.timeout_seconds, challenge=token_urlsafe(24)):
            raise StateError(400, "HANDSHAKE_FAILED", "The webhook endpoint did not return the challenge.")

    def _run(self):
        while not self._stop.is_set():
            job = self._next_job()
            if job is None:
                self._wake.wait(0.05)
                self._wake.clear()
                continue
            body = json.dumps([{
                "specversion": "1.0",
                "id": job["event_id"],
                "source": "/default/sap.b1/" + quote(job["company"], safe=""),
                "type": "sap.b1.BusinessPartners.Created.v1",
                "subject": job["card_code"],
                "time": _utc(job["created"]),
                "datacontenttype": "application/json",
                "data": {"CardCode": job["card_code"]},
            }], separators=(",", ":")).encode("utf-8")
            try:
                status = _callback(job["url"], self.timeout_seconds, body=body)
            except StateError:
                status = 400
            self._complete_job(job, status)

    def _next_job(self):
        with self.store._transaction(write=True) as db:
            now = time()
            self._expire(db, now)
            row = db.execute(
                """SELECT e.*, d.subscription, d.attempts, s.url
                   FROM webhook_deliveries d
                   JOIN webhook_subscriptions s ON s.id = d.subscription
                   JOIN webhook_events e ON e.sequence = d.event
                   JOIN webhook_enabled c ON c.company = s.company
                   WHERE d.status = 'New' AND s.state != 'Inactive' AND d.next_attempt <= ?
                     AND (d.claim_until IS NULL OR d.claim_until <= ?) AND e.created > ?
                     AND (d.replay = 1 OR NOT EXISTS (
                         SELECT 1 FROM webhook_subscriptions replay
                         JOIN webhook_enabled enabled ON enabled.company = replay.company
                         WHERE replay.replaying = 1))
                     AND d.event = (SELECT MIN(head.event) FROM webhook_deliveries head
                                    WHERE head.subscription = s.id AND head.status = 'New')
                   ORDER BY d.next_attempt, d.event, d.subscription LIMIT 1""",
                (now, now, now - self.ttl_seconds),
            ).fetchone()
            if row is None:
                return None
            claim = str(uuid4())
            db.execute(
                """UPDATE webhook_deliveries SET claim = ?, claim_until = ?
                   WHERE event = ? AND subscription = ?""",
                (claim, now + max(1, self.timeout_seconds * 2), row["sequence"], row["subscription"]),
            )
            return {**row, "claim": claim}

    def _expire(self, db, now):
        db.execute(
            """UPDATE webhook_deliveries SET status = 'Archived', claim = NULL, claim_until = NULL
               WHERE event IN (SELECT sequence FROM webhook_events WHERE created <= ?)
                 AND status IN ('New', 'Failed') AND (claim_until IS NULL OR claim_until <= ?)""",
            (now - self.ttl_seconds, now),
        )
        db.execute("DELETE FROM webhook_events WHERE created <= ?", (now - self.retention_seconds,))
        expired = db.execute(
            """SELECT id FROM webhook_subscriptions
               WHERE state = 'Exceptional' AND NOT EXISTS (
                 SELECT 1 FROM webhook_deliveries
                 WHERE subscription = webhook_subscriptions.id AND status = 'New' AND attempts > 0)"""
        ).fetchall()
        for row in expired:
            _inactivate(db, row["id"])
        db.execute(
            """UPDATE webhook_subscriptions SET replaying = 0
               WHERE replaying = 1 AND NOT EXISTS (
                 SELECT 1 FROM webhook_deliveries
                 WHERE subscription = webhook_subscriptions.id AND status = 'New' AND replay = 1)"""
        )

    def _complete_job(self, job, status):
        now = time()
        success = status is not None and 200 <= status < 300
        retriable = status is None or status in (408, 429) or 500 <= status < 600
        attempts = job["attempts"] + 1
        retry = retriable and attempts <= self.retry_count and now < job["created"] + self.ttl_seconds
        retry_at = now + min(
            self.retry_seconds * (2 ** min(attempts - 1, 1023)), self.ttl_seconds,
        ) if retry else 0
        delivery_status = "Delivered" if success else "New" if retry else "Failed"
        subscription = job["subscription"]
        with self.store._transaction(write=True) as db:
            updated = db.execute(
                """UPDATE webhook_deliveries
                   SET status = ?, attempts = ?, next_attempt = ?, claim = NULL, claim_until = NULL
                   WHERE event = ? AND subscription = ? AND claim = ?""",
                (delivery_status, attempts, retry_at, job["sequence"], subscription, job["claim"]),
            )
            if not updated.rowcount:
                return
            if success:
                db.execute(
                    """UPDATE webhook_subscriptions
                       SET state = 'Active', cursor = ?, replaying = EXISTS (
                           SELECT 1 FROM webhook_deliveries
                           WHERE subscription = webhook_subscriptions.id AND status = 'New' AND replay = 1)
                       WHERE id = ?""",
                    (job["sequence"], subscription),
                )
            elif retry:
                db.execute("UPDATE webhook_subscriptions SET state = 'Exceptional' WHERE id = ?", (subscription,))
            else:
                _inactivate(db, subscription)


def _skip_pending(db, subscription, status):
    db.execute(
        """UPDATE webhook_deliveries SET status = ?, claim = NULL, claim_until = NULL
           WHERE subscription = ? AND status = 'New'""",
        (status, subscription),
    )


def _inactivate(db, subscription):
    db.execute(
        "UPDATE webhook_subscriptions SET state = 'Inactive', replaying = 0 WHERE id = ?",
        (subscription,),
    )
    _skip_pending(db, subscription, "Failed")


def _subscription(db, company, webhook_id):
    row = db.execute(
        "SELECT * FROM webhook_subscriptions WHERE company = ? AND webhook_id = ?",
        (company, webhook_id),
    ).fetchone()
    if row is None:
        raise _missing("EventSubscriptions", webhook_id)
    return row


def _subscription_info(row):
    return {
        "WebhookID": row["webhook_id"], "WebhookURL": row["url"], "AuthenticationType": "None",
        "Handshake": row["handshake"], "EventCollection": [_EVENT], "State": row["state"],
        "WorkMode": "Replay" if row["replaying"] else "Standard",
    }


def _check_unique_url(db, company, url, exclude=0):
    if db.execute(
        "SELECT 1 FROM webhook_subscriptions WHERE company = ? AND url = ? AND id != ?",
        (company, url, exclude),
    ).fetchone():
        raise StateError(409, "DUPLICATE_KEY", "This company already has a subscription for the URL.")


def _check_new_subscription(db, company, key, url):
    _require_enabled(db, company)
    if db.execute(
        "SELECT 1 FROM webhook_subscriptions WHERE company = ? AND webhook_id = ?", (company, key),
    ).fetchone():
        raise StateError(409, "DUPLICATE_KEY", "This company already has a subscription with that WebhookID.")
    _check_unique_url(db, company, url)


def _latest_event(db, company):
    return db.execute(
        "SELECT COALESCE(MAX(sequence), 0) FROM webhook_events WHERE company = ?", (company,),
    ).fetchone()[0]


def _register(handler, company):
    payload = handler._json_body()
    _fields(payload, ("WebhookID", "WebhookURL", "AuthenticationType", "Handshake", "EventCollection"))
    key = _required_text(payload, "WebhookID")
    url = _required_text(payload, "WebhookURL")
    _callback_target(url)
    handshake = payload["Handshake"]
    if payload["AuthenticationType"] != "None" or handshake not in ("tYES", "tNO"):
        raise _invalid("AuthenticationType must be None and Handshake must be tYES or tNO.")
    if payload["EventCollection"] != [_EVENT]:
        raise _invalid("Only BusinessPartners.Created is supported in EventCollection.")
    store = handler.server.store
    if handshake == "tYES":
        with store._transaction() as db:
            _check_new_subscription(db, company, key, url)
        handler.server.messenger.handshake(url)
    with store._transaction(write=True) as db:
        _check_new_subscription(db, company, key, url)
        db.execute(
            """INSERT INTO webhook_subscriptions (company, webhook_id, url, handshake, cursor)
               VALUES (?, ?, ?, ?, ?)""",
            (company, key, url, handshake, _latest_event(db, company)),
        )
        return _subscription_info(_subscription(db, company, key))


def _resume(db, company, row):
    _skip_pending(db, row["id"], "Archived")
    db.execute(
        """UPDATE webhook_deliveries SET status = 'Archived' WHERE subscription = ? AND status = 'Failed'""",
        (row["id"],),
    )
    db.execute(
        """UPDATE webhook_subscriptions SET state = 'Active', replaying = 0, cursor = MAX(cursor, ?)
           WHERE id = ?""",
        (_latest_event(db, company), row["id"]),
    )


def _replay(db, company, row, ttl_seconds):
    changed = db.execute(
        """UPDATE webhook_deliveries
           SET status = 'New', replay = 1, attempts = 0, next_attempt = 0, claim = NULL, claim_until = NULL
           WHERE subscription = ? AND status != 'Delivered' AND event IN (
               SELECT sequence FROM webhook_events WHERE company = ? AND sequence > ? AND created > ?
           )""",
        (row["id"], company, row["cursor"], time() - ttl_seconds),
    ).rowcount
    db.execute(
        "UPDATE webhook_subscriptions SET state = 'Active', replaying = ? WHERE id = ?",
        (bool(changed), row["id"]),
    )


def _check_action(row, action):
    if action != "Handshake" and row["state"] != "Inactive":
        raise StateError(409, "INVALID_STATE", f"{action} requires an Inactive subscription.")
    if action in ("Handshake", "Replay") and row["handshake"] != "tYES":
        raise StateError(409, "INVALID_STATE", f"{action} requires a configured handshake.")


def _run_action(handler, company, key, action):
    store = handler.server.store
    messenger = handler.server.messenger
    with store._transaction() as db:
        _require_enabled(db, company)
        original = _subscription(db, company, key)
        _check_action(original, action)
    if action != "Replay" and original["handshake"] == "tYES":
        messenger.handshake(original["url"])
    with store._transaction(write=True) as db:
        _require_enabled(db, company)
        row = _subscription(db, company, key)
        if row["id"] != original["id"] or row["url"] != original["url"]:
            raise StateError(409, "INVALID_STATE", "The subscription changed during the operation.")
        _check_action(row, action)
        if action == "Resume":
            _resume(db, company, row)
        elif action == "Replay":
            _replay(db, company, row, messenger.ttl_seconds)
    messenger.wake()


def _notification_rows(db, company, key, ttl):
    now = time()
    rows = db.execute(
        """SELECT e.*,
                  COUNT(d.event) AS deliveries,
                  SUM(CASE WHEN d.status = 'Delivered' THEN 1 ELSE 0 END) AS delivered,
                  SUM(CASE WHEN d.status = 'Failed' THEN 1 ELSE 0 END) AS failed,
                  SUM(CASE WHEN d.status = 'Archived' THEN 1 ELSE 0 END) AS archived,
                  MAX(d.replay = 1 AND d.status = 'New') AS replaying,
                  MAX(d.replay = 1 AND d.status = 'Delivered') AS replayed
           FROM webhook_events e LEFT JOIN webhook_deliveries d ON d.event = e.sequence
           WHERE e.company = ? AND (? IS NULL OR e.event_id = ?)
           GROUP BY e.sequence ORDER BY e.sequence""",
        (company, key, key),
    )
    for row in rows:
        if row["delivered"]:
            status = "Delivered" if row["deliveries"] == row["delivered"] else "PartiallyDelivered"
        elif (row["deliveries"] and row["archived"] == row["deliveries"]) or row["created"] <= now - ttl:
            status = "Archived"
        elif row["failed"]:
            status = "Failed"
        else:
            status = "New"
        created = _utc(row["created"])
        yield {
            "EventID": row["event_id"], "SourceDB": company, "BusinessObject": _EVENT["BusinessObject"],
            "Operation": _EVENT["TransactionType"], "Status": status,
            "ReplayState": "Replaying" if row["replaying"] else "Completed" if row["replayed"] else "None",
            "FieldNames": "CardCode", "FieldValues": row["card_code"],
            "CreateDate": created[:10] + "T00:00:00Z", "CreateTime": created[11:-1],
        }


def _send_results(handler, entity, query, rows, *, key=None):
    fields = _SUBSCRIPTION_FIELDS if entity == "EventSubscriptions" else _NOTIFICATION_FIELDS
    context = f"{handler.metadata_url}#{entity}"
    if key is not None:
        if not rows:
            raise _missing(entity, key)
        row, _ = apply_query(entity, query, rows[0], keyed=True, fields=fields)
        handler._send_json(200, {"@odata.context": context + "/$entity", **row})
        return
    page_size = handler._preferred_page_size()
    headers = ()
    if page_size is None:
        page_size = handler.server.page_size
    else:
        headers = (("Preference-Applied", f"odata.maxpagesize={page_size}"),)
    rows, continuation = apply_query(entity, query, rows, page_size=page_size, fields=fields)
    result = {"@odata.context": context, "value": rows}
    if continuation is not None:
        result["@odata.nextLink"] = f"{handler.root}{entity}?{continuation}"
    handler._send_json(200, result, headers=headers)


def _admin(handler, company, name):
    if name == "CompanyService_GetAdminInfo":
        handler._require_method("GET")
        with handler.server.store._transaction() as db:
            enabled = _enabled(db, company)
        handler._send_json(200, {"EnableWebhook": "tYES" if enabled else "tNO"})
        return

    handler._require_method("POST")
    payload = handler._json_body()
    _fields(payload, ("AdminInfo",))
    settings = payload["AdminInfo"]
    _fields(settings, ("EnableWebhook",))
    flag = settings["EnableWebhook"]
    if flag not in ("tNO", "tYES"):
        raise _invalid("EnableWebhook must be tYES or tNO.")
    with handler.server.store._transaction(write=True) as db:
        if flag == "tYES":
            db.execute("INSERT OR IGNORE INTO webhook_enabled (company) VALUES (?)", (company,))
        else:
            db.execute("DELETE FROM webhook_enabled WHERE company = ?", (company,))
    handler.server.messenger.wake()
    handler._send(204)


def dispatch(handler, session, segment, query):
    if segment in _ADMIN_ROUTES or segment == _CATALOG:
        if session.role != "writer":
            raise StateError(403, "FORBIDDEN", "This session cannot access webhooks.")
        if query:
            raise _invalid("Query options are unsupported on this operation.")
        if segment in _ADMIN_ROUTES:
            _admin(handler, session.company, segment)
        else:
            handler._require_method("GET")
            with handler.server.store._transaction() as db:
                _require_enabled(db, session.company)
            handler._send_json(200, {
                "@odata.context": f"{handler.metadata_url}#SAPB1.EventCatagory",
                "Version": "1.0",
                "Description": "SAP Business One Event Catalog",
                "value": [{"BusinessObject": "BusinessPartners", "ObjectType": "2", "TransactionTypes": "Created"}],
            })
        return True

    entity, opening, rest = segment.partition("(")
    if entity not in ("EventSubscriptions", "EventNotifications"):
        return False
    if session.role != "writer":
        raise StateError(403, "FORBIDDEN", "This session cannot access webhooks.")
    key = None
    action = None
    if opening:
        # Greedy key matching accommodates percent-decoded slashes inside quoted identifiers.
        match = re.fullmatch(r"'((?:[^']|'')*)'\)(?:/([^/]+))?", rest)
        if match is None:
            raise _invalid("Expected an OData string key.")
        key = match[1].replace("''", "'")
        action = match[2]
    company = session.company
    store = handler.server.store
    with store._transaction() as db:
        _require_enabled(db, company)

    if action is not None:
        if entity != "EventSubscriptions" or action not in _ACTIONS:
            raise StateError(404, "NOT_FOUND", "Unknown webhook action.")
        handler._require_method("POST")
        if query or handler._json_body(optional=True):
            raise _invalid(f"{action} does not accept query options or fields.")
        _run_action(handler, company, key, action)
        handler._send(204)
        return True

    if entity == "EventNotifications":
        handler._require_method("GET")
        with store._transaction() as db:
            rows = list(_notification_rows(db, company, key, handler.server.messenger.ttl_seconds))
        _send_results(handler, entity, query, rows, key=key)
        return True

    handler._require_method(*(("GET", "POST") if key is None else ("GET", "PATCH", "DELETE")))
    if handler.command == "GET":
        with store._transaction() as db:
            if key is None:
                rows = [_subscription_info(row) for row in db.execute(
                    "SELECT * FROM webhook_subscriptions WHERE company = ?", (company,),
                )]
            else:
                rows = [_subscription_info(_subscription(db, company, key))]
        _send_results(handler, entity, query, rows, key=key)
        return True

    if query:
        raise _invalid("Query options are unsupported on this operation.")
    if handler.command == "POST":
        row = _register(handler, company)
        encoded = quote(row["WebhookID"].replace("'", "''"), safe="'")
        handler._send_json(201, {"@odata.context": f"{handler.metadata_url}#{entity}/$entity", **row},
                           headers=(("Location", f"{handler.root}{entity}('{encoded}')"),))
        return True
    if handler.command == "PATCH":
        payload = handler._json_body()
        _fields(payload, ("WebhookURL",))
        url = _required_text(payload, "WebhookURL")
        _callback_target(url)
        with store._transaction(write=True) as db:
            _require_enabled(db, company)
            row = _subscription(db, company, key)
            _check_unique_url(db, company, url, row["id"])
            db.execute("UPDATE webhook_subscriptions SET url = ? WHERE id = ?", (url, row["id"]))
    else:
        with store._transaction(write=True) as db:
            _require_enabled(db, company)
            row = _subscription(db, company, key)
            _skip_pending(db, row["id"], "Archived")
            db.execute("DELETE FROM webhook_subscriptions WHERE id = ?", (row["id"],))
    handler.server.messenger.wake()
    handler._send(204)
    return True
