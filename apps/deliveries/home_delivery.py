"""HomeDelivery - every delivery on its way to the flat, as one entity: sensor.home_delivery.

Each source is a reader that returns Delivery records. Wolt comes from the Wait for Wolt integration's
entities, found by name so a new venue needs no config; Nemlig comes from the signed-in homepage's featured
order, polled slowly until the delivery day; parcels come from the Parcel Aggregator's incoming and delivered
lists, one source per carrier, Amazon's own parcels only where no carrier tracks the package. A ledger remembers
what the readers cannot: that an order ended (kept KEEP_ENDED_S) and that one went missing (held HOLD_MISSING_S in
case its source blinked).

A parcel is listed only when it matters today: out for delivery, registered or in transit with an expected time
that falls today, or delivered. Everything else the aggregator holds (days away, for or at a pickup point, returning,
a problem, an unmapped status, old parcels) stays out of the deliveries and is published as upcoming. The
aggregator's parcel has no stops-away or live ETA, only planned_from and planned_to, read by planned_times.

The carrier integrations poll slowly, so a street-door ring in sensor.intercom_visit while door_courier is a parcel
makes the app press that carrier's refresh button (the refresh_buttons arg, source -> button entity) REFRESH_AFTER_S
seconds after the ring, each press skipped once the carrier has no undelivered parcel left.

A courier often leaves a parcel outside the door without ringing the apartment doorbell, and some get into the building
without ringing the street door. With the landing_entity arg set, its presence sensor going on while door_courier is a
parcel watches every carrier with a button and a parcel out for delivery whose courier courier_plausible finds plausible
now, since any of them may have come (not when the apartment door was opened or its doorbell rung in the
APARTMENT_USED_S before: someone from the flat went out). When the sensor goes off within LANDING_WATCH_S (the courier
came up and left), each watched carrier's button is pressed at once and again REFRESH_AFTER_LANDING_S after, each press
skipped once the carrier has no undelivered parcel left, and the owner is told at once, "Your PostNord parcel is
probably outside the door." (with several carriers, "Your Airmee or PostNord parcel ..."): on the speakers while he is
home outside quiet hours, else by push. When the apartment door opened between the sensor going on and off, the parcel
was handed over and nothing is said; its doorbell ringing does not count. A carrier is not told about again for
TELL_AGAIN_AFTER_S, and what its parcels report afterwards is not announced.

state: the number of active deliveries (preparing, on_the_way, arriving).
attributes:
  deliveries      [{id, source: wolt|nemlig|<carrier slug, e.g. postnord>, kind: food|groceries|parcel, title
                  (a parcel's sender, else its carrier), stage: preparing|on_the_way|arriving|delivered|
                  cancelled, eta, window_start, window_end (ISO local), minutes_left, item_count}], active
                  first, each group by ETA or window start
  upcoming        [{id, source, title, status, planned_from, planned_to}]: the parcels the aggregator holds as
                  incoming that deliveries leaves out (not out for delivery, not expected today, not delivered).
                  id, source and title are built as in deliveries; status is the aggregator's own status word,
                  or to_pickup_point for one on its way to a pickup point;
                  planned_from and planned_to are ISO local times when the carrier gives them. Soonest planned
                  first, then as given
  next            the first active entry
  next_food       the first active entry of kind food
  courier_expected  an active delivery is on its way, near its ETA or inside its window
  food_courier_expected  the same, for food deliveries only
  door_courier_kind  food|groceries|parcel: what a ring at the door most likely is, for the doorbell wording. Food
                  counts whenever food_courier_expected; groceries when out for delivery (on_the_way
                  or arriving), parcels when out for delivery and parcel_plausible now. Food first, then groceries, then parcels
  door_courier    the entry whose courier a ring at the door most likely is (the first of door_courier_kind
                  counted above), None when door_courier_kind is None
  spoken          one short English answer for voice, food first
  reason          why the state is what it is

The state is published as a string.

The house timeline (`house_events_report`) gets one row when a delivery ends, per carrier and refresh ("Wolt order from Vita delivered", "2 Airmee parcels
delivered"), and one when a parcel is probably outside the door; a parcel of that carrier delivered
within OUTSIDE_COVERS_S after it adds none. What the first refresh after start-up finds ended is not
news. Food rows are for the whole household, the rest are admin only, like the dashboard's delivery audience.
"""

import json
import math
import re
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, time as clock_time, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests  # type: ignore

import appdaemon.plugins.hass.hassapi as hass  # type: ignore

HOUSE_TZ = ZoneInfo("Europe/Copenhagen")
ENTITY = "sensor.home_delivery"
TICK_S = 30
ACTIVE = ("preparing", "on_the_way", "arriving")
OUT = ("on_the_way", "arriving")
KEEP_ENDED_S = 1800
HOLD_MISSING_S = 600
COURIER_BEFORE_S = 1200
COURIER_AFTER_S = 1800

PARCELS_INCOMING = "sensor.parcel_aggregator_incoming_parcels"
PARCELS_DELIVERED = "sensor.parcel_aggregator_delivered_parcels"
AIRMEE_PARCEL_PREFIX = "sensor.airmee_parcel_"
PARCEL_NOT_YET_OUT = ("registered", "in_transit")
PARCEL_ARRIVING_S = 900
# PostNord's one time is the latest it comes, not when: its couriers come any time from 08:00 up to it.
DEADLINE_SOURCES = ("postnord",)
DEADLINE_FROM_HOUR = 8
CARRIER_BRANDS = {"posten_bring": "Bring"}
AMAZON = "amazon"
ATTEMPTED = "delivery attempted"
AMAZON_ORDER = re.compile(r"\d{3}-\d{7}-\d{7}")
DANISH_LETTERS = str.maketrans({"æ": "ae", "ø": "oe", "å": "aa"})

INTERCOM_VISIT = "sensor.intercom_visit"
STREET_DOORS = ("front door", "back door")
REFRESH_AFTER_S = (180, 360)
REFRESH_AFTER_LANDING_S = (60, 180, 360)
LANDING_WATCH_S = 600
TELL_AGAIN_AFTER_S = 1800
APARTMENT_USED_S = 60
PLAUSIBLE_WINDOW_MARGIN_S = 1800
PLAUSIBLE_HOURS = range(8, 18)
SPEAKERS_APP = "SonosNotifier"
PHONE_APP = "MobileNotifier"
PARCEL_PUSH_TITLE = "Parcel delivery"
FEED_EVENT = "house_events_report"
ENDED = ("delivered", "cancelled")
# Kinds whose timeline rows every resident sees; any other kind's rows are admin only.
PUBLIC_KINDS = ("food",)
DELIVERED_ICONS = {"food": "mdi:moped", "groceries": "mdi:cart", "parcel": "mdi:package-variant-closed-check"}
CANCELLED_ICON = "mdi:close-circle-outline"
OUTSIDE_ICON = "mdi:package-variant-closed"
OUTSIDE_COVERS_S = 7200

WOLT_DELIVERY = "sensor.wolt_delivery_"
# Asked of Home Assistant itself: AppDaemon 4.5.13's entity cache misses entities created after it started, and
# Wait for Wolt creates new entities for every order. The J stops AppDaemon's render_template from
# literal_eval-ing the JSON into a Python object.
WOLT_SENSORS = (
    "{% set ns = namespace(found=[]) %}"
    "{% for s in states.sensor if s.entity_id.startswith('sensor.wolt_delivery_') %}"
    "{% set ns.found = ns.found + [{'entity_id': s.entity_id, 'state': s.state, 'attributes': dict(s.attributes)}] %}"
    "{% endfor %}J{{ ns.found | to_json }}"
)

NEMLIG_SITE = "https://www.nemlig.com"
NEMLIG_FEATURED = "https://webapi.prod.knl.nemlig.it/productbff/api/web/orderHistory/orders/featured"
NEMLIG_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "da-DK,da;q=0.9,en;q=0.8",
    "User-Agent": "home-assistant-appdaemon-delivery/1.0",
    "Device-Size": "desktop",
    "Platform": "web",
    "Version": "11.201.0",
    "Referer": NEMLIG_SITE + "/",
    "Origin": NEMLIG_SITE,
}
NEMLIG_IDLE_S = 900
NEMLIG_ACTIVE_S = 90
NEMLIG_LEAD_S = 3600
NEMLIG_STALE_S = 10800
NEMLIG_MAX_AGE_S = 3600
NEMLIG_RETRY_S = 300
NEMLIG_AUTH_RETRY_S = 3600
NEMLIG_GUARD_S = 300
NEMLIG_TIMEOUT_S = 15
NEMLIG_LOGIN_MAX_AGE_S = 21600
NEMLIG_TOKEN_SKEW_S = 30


@dataclass(frozen=True)
class Delivery:
    id: str
    source: str
    kind: str
    title: str
    stage: str
    eta: float | None = None
    window_start: float | None = None
    window_end: float | None = None
    item_count: int | None = None
    ended_at: float | None = None
    carrier: str | None = None


def attributes(full):
    attrs = full.get("attributes") if isinstance(full, dict) else None
    return attrs if isinstance(attrs, dict) else {}


def epoch(value):
    """Seconds since the epoch for an ISO timestamp with an offset, None for anything else."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo else None


def iso(at):
    return datetime.fromtimestamp(at, HOUSE_TZ).isoformat(timespec="seconds") if at is not None else None


def count(value):
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def flag(value):
    return value is True or value == "true"


def local_day(at):
    return datetime.fromtimestamp(at, HOUSE_TZ).date()


def wolt_states(rendered):
    """Entity id -> {state, attributes} from the WOLT_SENSORS output; raises when it is anything else."""
    if not isinstance(rendered, str) or not rendered.startswith("J"):
        raise ValueError("unexpected template output")
    return {item["entity_id"]: item for item in json.loads(rendered[1:])
            if isinstance(item, dict) and isinstance(item.get("entity_id"), str)}


def wolt_stage(attrs):
    status = attrs.get("order_status")
    if status == "delivered":
        return "delivered"
    if status in ("cancelled", "failed"):
        return "cancelled"
    if attrs.get("order_status_type") != "IN_PROGRESS":
        return None
    if flag(attrs.get("is_arriving_soon")):
        return "arriving"
    if flag(attrs.get("delivering_your_order")):
        return "on_the_way"
    return "preparing"


def wolt_home_flag(full):
    if not isinstance(full, dict) or full.get("state") == "unavailable":
        return None
    flag = attributes(full).get("delivers_to_home")
    return flag if isinstance(flag, bool) else None


def wolt_deliveries(states):
    """Read each confirmed home order's details directly from its tracking sensor."""
    found = []
    for entity_id, full in states.items():
        if not entity_id.startswith(WOLT_DELIVERY) or wolt_home_flag(full) is not True:
            continue
        attrs = attributes(full)
        stage = wolt_stage(attrs)
        if stage is None:
            continue
        key = entity_id[len(WOLT_DELIVERY):]
        venue = attrs.get("venue_name")
        eta = epoch(attrs.get("estimated_arrival"))
        if eta is None:
            eta = epoch(attrs.get("delivery_eta"))
        found.append(Delivery(f"wolt:{key}", "wolt", "food", venue if isinstance(venue, str) and venue else "Wolt",
                              stage, eta=eta, item_count=count(attrs.get("item_count"))))
    return found


def interval(value):
    if not isinstance(value, dict):
        return None
    start, end = epoch(value.get("start")), epoch(value.get("end"))
    return (start, end) if start is not None and end is not None and start < end else None


def nemlig_delivery(order, now):
    """The Delivery for the homepage's featured order; None when there is nothing to track: no order, a
    finished one offered for reorder, one booked for a later day, or one the shop never closed."""
    if not isinstance(order, dict):
        return None
    status = order.get("orderStatus")
    if not isinstance(status, str) or status == "Reorder":
        return None
    booked = interval(order.get("timeslotInterval"))
    start, end = interval(order.get("deliveryInterval")) or booked or (None, None)
    at = epoch(order.get("deliveryTime"))
    if status == "Delivered":
        return Delivery("nemlig", "nemlig", "groceries", "Nemlig", "delivered", window_start=start, window_end=end,
                        ended_at=at)
    if booked and now > booked[1] + NEMLIG_STALE_S:
        return None
    en_route = status == "EnRoute"
    if not en_route and booked and local_day(booked[0]) > local_day(now):
        return None
    return Delivery("nemlig", "nemlig", "groceries", "Nemlig", "on_the_way" if en_route else "preparing",
                    eta=at if en_route else None, window_start=start, window_end=end)


def nemlig_poll_s(order, now):
    """Seconds to the next poll: NEMLIG_IDLE_S, but NEMLIG_ACTIVE_S from NEMLIG_LEAD_S before the booked
    window until the order is delivered."""
    if not isinstance(order, dict) or order.get("orderStatus") in (None, "Reorder", "Delivered"):
        return NEMLIG_IDLE_S
    if order.get("orderStatus") == "EnRoute":
        return NEMLIG_ACTIVE_S
    booked = interval(order.get("timeslotInterval"))
    if booked is None or now > booked[1] + NEMLIG_STALE_S:
        return NEMLIG_IDLE_S
    return min(NEMLIG_IDLE_S, max(NEMLIG_ACTIVE_S, booked[0] - NEMLIG_LEAD_S - now))


class NemligAuthError(Exception):
    pass


class NemligClient:
    """The nemlig.com web login and the homepage's featured order. Blocking: run it off the app's thread."""

    def __init__(self, user, password, http=None, clock=time.time):
        self._user = user
        self._password = password
        self._http = http or requests.Session()
        self._clock = clock
        self._xsrf = None
        self._bearer = None
        self._expires = 0.0
        self._logged_in_at = None

    def featured_order(self):
        """The featured order object, None when the account has none."""
        for attempt in (1, 2):
            self._ensure_session()
            response = self._http.get(NEMLIG_FEATURED, headers=self._headers(bearer=True), timeout=NEMLIG_TIMEOUT_S)
            if response.status_code == 401 and attempt == 1:
                self._logged_in_at = None
                continue
            response.raise_for_status()
            body = response.json()
            order = body.get("order") if isinstance(body, dict) else None
            return order if isinstance(order, dict) else None

    def _headers(self, bearer=False):
        headers = dict(NEMLIG_HEADERS)
        headers["X-Correlation-Id"] = str(uuid.uuid4())
        if self._xsrf:
            headers["X-XSRF-TOKEN"] = self._xsrf
        if bearer and self._bearer:
            headers["Authorization"] = "Bearer " + self._bearer
        return headers

    def _ensure_session(self):
        now = self._clock()
        if self._logged_in_at is None or now - self._logged_in_at > NEMLIG_LOGIN_MAX_AGE_S:
            self._login()
        elif now >= self._expires - NEMLIG_TOKEN_SKEW_S:
            self._token()

    def _token(self):
        response = self._http.get(NEMLIG_SITE + "/webapi/Token", headers=self._headers(), timeout=NEMLIG_TIMEOUT_S)
        response.raise_for_status()
        body = response.json()
        self._bearer = body["access_token"]
        self._expires = self._clock() + float(body.get("expires_in") or 300)

    def _login(self):
        response = self._http.get(NEMLIG_SITE + "/webapi/AntiForgery", headers=self._headers(), timeout=NEMLIG_TIMEOUT_S)
        response.raise_for_status()
        self._xsrf = response.json()["Value"]
        self._token()
        response = self._http.post(
            NEMLIG_SITE + "/webapi/login", headers=self._headers(bearer=True), timeout=NEMLIG_TIMEOUT_S,
            json={"Username": self._user, "Password": self._password, "CheckForExistingProducts": True,
                  "DoMerge": True, "AppInstalled": False, "SaveExistingBasket": False})
        if response.status_code in (401, 403):
            raise NemligAuthError(f"login rejected (HTTP {response.status_code})")
        response.raise_for_status()
        self._token()
        self._logged_in_at = self._clock()


def poll_nemlig(client):
    """One poll, run on the executor. Never raises: a failure comes back as {"ok": False, ...}."""
    try:
        return {"ok": True, "order": client.featured_order()}
    except NemligAuthError as error:
        return {"ok": False, "auth": True, "error": str(error)}
    except Exception as error:
        return {"ok": False, "error": f"{type(error).__name__}: {error}"[:200]}


def tidy(value):
    """A display string without stray whitespace; '' for anything that is not a string."""
    return " ".join(value.split()) if isinstance(value, str) else ""


def parcel_identity(parcel):
    """(carrier, source, barcode) of an aggregator parcel, source being the carrier as a slug with æ, ø and å spelled
    ae, oe and aa, and carrier its name as CARRIER_BRANDS gives it for that source, else as the aggregator spells it;
    None for anything that is not a parcel with a carrier and a barcode."""
    if not isinstance(parcel, dict):
        return None
    carrier, barcode = tidy(parcel.get("carrier")), tidy(parcel.get("barcode"))
    source = re.sub(r"[^a-z0-9]+", "_", carrier.lower().translate(DANISH_LETTERS)).strip("_")
    return (CARRIER_BRANDS.get(source, carrier), source, barcode) if source and barcode else None


def parcel_day(parcel):
    """The local day a parcel was delivered or is planned for; None when it gives no time."""
    for key in ("delivered_at", "planned_from", "planned_to"):
        at = epoch(parcel.get(key))
        if at is not None:
            return local_day(at)
    return None


def amazon_order(parcels):
    """One parcel for the Amazon items of one order due the same day: delivered only when every item is, else the
    first item still under way. Its barcode is the lowest item barcode, so it keeps its id when the day moves."""
    under_way = [parcel for parcel in parcels if parcel.get("status") != "delivered"]
    return {**(under_way or parcels)[0], "barcode": min(tidy(parcel.get("barcode")) for parcel in parcels)}


def amazon_copy(parcel, identity):
    """Whether a parcel is Amazon's own listing: under carrier Amazon, or handed to a carrier but still linking to
    Amazon's tracker, where it carries the carrier's shipment id and Amazon's day-long estimate."""
    url = parcel.get("url")
    host = (urlparse(url).hostname or "") if isinstance(url, str) else ""
    return identity[1] == AMAZON or AMAZON in host.split(".")


def attempt_failed(parcel):
    """Whether Amazon's parcel had a failed delivery: Amazon Orders keeps it out for delivery until the next try, days
    later."""
    return parcel.get("status") == "out_for_delivery" and tidy(parcel.get("raw_status")).lower().startswith(ATTEMPTED)


def without_amazon_copies(lists):
    """The aggregator's lists with Amazon's own parcels cut to one per order and day (an order sent on several days
    stays several parcels), and dropped where a carrier already tracks the package: a carrier parcel with Amazon's
    barcode (its tracking id, when Amazon has one), one from an Amazon sender on the same day, or, after a failed
    delivery, one from an Amazon sender still under way at the same carrier. Amazon lists every item of an order as a
    parcel (barcode order id plus item) and hands most to carriers whose own parcels carry the courier, window and
    ETA, so the carrier's is kept."""
    carried, days, carriers = set(), set(), set()
    for parcels in lists:
        for parcel in parcels:
            identity = parcel_identity(parcel)
            if identity is None or amazon_copy(parcel, identity):
                continue
            carried.add(identity[2])
            if AMAZON in tidy(parcel.get("sender")).lower():
                days.add(parcel_day(parcel))
                if parcel.get("status") != "delivered":
                    carriers.add(identity[1])
    days.discard(None)
    result = []
    for parcels in lists:
        kept, orders = [], {}
        for parcel in parcels:
            identity = parcel_identity(parcel)
            if identity is None or not amazon_copy(parcel, identity):
                kept.append(parcel)
            elif identity[2] not in carried:
                if attempt_failed(parcel):
                    if identity[1] in carriers:
                        continue
                    parcel = {**parcel, "status": "unknown"}
                order = AMAZON_ORDER.match(identity[2])
                key = (order.group(0), parcel_day(parcel)) if order else (identity[2], None)
                orders.setdefault(key, []).append(parcel)
        kept.extend(order for order in map(amazon_order, orders.values()) if parcel_day(order) not in days)
        result.append(kept)
    return result


def airmee_etas(states):
    """{barcode: drop-off ETA in seconds since the epoch} from the Airmee parcel sensors among `states` (entity id
    to state dict), read from the raw `dropoff_eta` the aggregator leaves out: decimal seconds as a string."""
    etas = {}
    for entity_id, full in states.items():
        if not entity_id.startswith(AIRMEE_PARCEL_PREFIX):
            continue
        attrs = attributes(full)
        raw, barcode = attrs.get("raw"), tidy(attrs.get("barcode"))
        value = raw.get("dropoff_eta") if isinstance(raw, dict) else None
        try:
            eta = float(value)
        except (TypeError, ValueError):
            continue
        if barcode and eta > 0:
            etas[barcode] = eta
    return etas


def ends_the_day(at):
    return (datetime.fromtimestamp(at, HOUSE_TZ) + timedelta(seconds=1)).time() == clock_time.min


def planned_times(source, start, end):
    """(eta, window_start, window_end) a parcel's planned_from and planned_to really tell. The integrations fill in
    23:59:59 when the carrier names one moment, or only a day (from 00:00): that end says nothing, and a bare day gives
    no time at all. The one moment of a DEADLINE_SOURCES carrier closes a window from DEADLINE_FROM_HOUR."""
    if start is None:
        return None, None, None
    if end is not None and start < end and not ends_the_day(end):
        return None, start, end
    moment = datetime.fromtimestamp(start, HOUSE_TZ)
    if moment.time() == clock_time.min:
        return None, None, None
    if source in DEADLINE_SOURCES:
        opens = moment.replace(hour=DEADLINE_FROM_HOUR, minute=0, second=0, microsecond=0).timestamp()
        return (None, opens, start) if opens < start else (None, None, None)
    return start, None, None


def still_out(lists, out_on, now):
    """The aggregator's lists with a parcel that was out for delivery earlier today kept out for delivery: PostNord sets
    one back to in transit while its courier is still on the round. One since given a new time on another day has been
    postponed and is not. `out_on` ({(source, barcode): (day, planned_from)}) is updated."""
    today = local_day(now)
    result = []
    for parcels in lists:
        kept = []
        for parcel in parcels:
            identity = parcel_identity(parcel)
            if identity is not None:
                key, status, planned = identity[1:], parcel.get("status"), epoch(parcel.get("planned_from"))
                day, planned_then = out_on.get(key, (None, None))
                if status == "out_for_delivery":
                    out_on[key] = (today, planned)
                elif status == "in_transit" and day == today \
                        and (planned in (None, planned_then) or local_day(planned) == today):
                    parcel = {**parcel, "status": "out_for_delivery"}
            kept.append(parcel)
        result.append(kept)
    for key in [key for key, (day, _) in out_on.items() if day != today]:
        del out_on[key]
    return result


def parcel_delivery(parcel, now, etas=None):
    """The Delivery for one Parcel Aggregator parcel; None unless it comes to the flat and matters today: out for
    delivery, registered or in transit with an expected time today, or delivered. One for a pickup point never comes
    to the flat. `etas` gives the carrier's own ETA by barcode, kept next to the window. Arriving means the ETA is
    within PARCEL_ARRIVING_S or past. A delivered parcel ends when its carrier says; the ledger dates it otherwise."""
    identity = parcel_identity(parcel)
    if identity is None or parcel.get("pickup") is True:
        return None
    carrier, source, barcode = identity
    start = epoch(parcel.get("planned_from"))
    eta, window_start, window_end = planned_times(source, start, epoch(parcel.get("planned_to")))
    if start is not None and local_day(start) != local_day(now):
        eta = window_start = window_end = None
    times = {"eta": (etas or {}).get(barcode, eta), "window_start": window_start, "window_end": window_end}
    status, ended_at = parcel.get("status"), None
    if status == "out_for_delivery":
        soon = times["eta"] is not None and times["eta"] - now <= PARCEL_ARRIVING_S
        stage = "arriving" if soon else "on_the_way"
    elif status in PARCEL_NOT_YET_OUT and start is not None and local_day(start) == local_day(now):
        stage = "preparing"
    elif status == "delivered":
        stage, ended_at = "delivered", epoch(parcel.get("delivered_at"))
    else:
        return None
    return Delivery(f"{source}:{barcode}", source, "parcel", tidy(parcel.get("sender")) or carrier, stage,
                    ended_at=ended_at, carrier=carrier, **times)


def parcel_deliveries(lists, now, etas=None):
    """Deliveries from the aggregator's parcel lists. A parcel in two lists is delivered if either says so:
    that end is final."""
    found = {}
    for parcels in lists:
        for parcel in parcels:
            delivery = parcel_delivery(parcel, now, etas)
            if delivery and (delivery.id not in found or delivery.stage == "delivered"):
                found[delivery.id] = delivery
    return list(found.values())


def upcoming_parcels(parcels, listed):
    """The incoming parcels whose id is not in `listed` (the published deliveries) and that are not delivered:
    what is on its way but not today's. Soonest planned first, then as given."""
    seen, found = set(listed), []
    for parcel in parcels:
        identity = parcel_identity(parcel)
        if identity is None or parcel.get("status") == "delivered":
            continue
        carrier, source, barcode = identity
        id_ = f"{source}:{barcode}"
        if id_ in seen:
            continue
        seen.add(id_)
        start, end = epoch(parcel.get("planned_from")), epoch(parcel.get("planned_to"))
        eta, window_start, window_end = planned_times(source, start, end)
        if eta is not None:
            start, end = eta, None
        elif window_start is not None:
            start, end = window_start, window_end
        status = parcel.get("status")
        if parcel.get("pickup") is True and status in (*PARCEL_NOT_YET_OUT, "out_for_delivery"):
            status = "to_pickup_point"
        planned = start if start is not None else end
        found.append((math.inf if planned is None else planned,
                      {"id": id_, "source": source, "title": tidy(parcel.get("sender")) or carrier,
                       "status": status if isinstance(status, str) and status else "unknown",
                       "planned_from": iso(start), "planned_to": iso(end)}))
    found.sort(key=lambda item: item[0])
    return [item for _, item in found]


class Ledger:
    """What the readers cannot know: that a delivery ended, and when."""

    def __init__(self, keep_s=KEEP_ENDED_S, hold_s=HOLD_MISSING_S):
        self._keep_s = keep_s
        self._hold_s = hold_s
        self._records = {}

    def discard(self, delivery_id):
        self._records.pop(delivery_id, None)

    def update(self, observed, now):
        """Fold in one round of observations; returns the deliveries to publish. An ended delivery counts only
        if it was seen alive or its source says when it ended; a missing active one is held for a while."""
        seen = set()
        for delivery in observed:
            seen.add(delivery.id)
            record = self._records.get(delivery.id)
            if delivery.stage in ACTIVE:
                self._records[delivery.id] = {"delivery": delivery, "ended_at": None, "missing_since": None}
                continue
            ended_at = record["ended_at"] if record else None
            if ended_at is None:
                ended_at = delivery.ended_at
            if ended_at is None and record is not None:
                ended_at = now
            if ended_at is not None:
                self._records[delivery.id] = {"delivery": delivery, "ended_at": ended_at, "missing_since": None}
        kept = {}
        for id_, record in self._records.items():
            if id_ not in seen and record["ended_at"] is None and record["missing_since"] is None:
                record["missing_since"] = now
            if record["ended_at"] is not None and now - record["ended_at"] >= self._keep_s:
                continue
            if record["missing_since"] is not None and now - record["missing_since"] >= self._hold_s:
                continue
            kept[id_] = record
        self._records = kept
        return [record["delivery"] for record in kept.values()]


def sort_key(delivery):
    return (delivery.stage not in ACTIVE, delivery.eta or delivery.window_start or math.inf, delivery.id)


def entry(delivery, now):
    minutes = None
    if delivery.stage in ACTIVE and delivery.eta is not None:
        minutes = max(0, math.ceil((delivery.eta - now) / 60))
    return {"id": delivery.id, "source": delivery.source, "kind": delivery.kind, "title": delivery.title,
            "stage": delivery.stage, "eta": iso(delivery.eta), "window_start": iso(delivery.window_start),
            "window_end": iso(delivery.window_end), "minutes_left": minutes, "item_count": delivery.item_count}


def courier_expected(active, now):
    """(expected, why): some active delivery is on its way, is within COURIER_BEFORE_S..COURIER_AFTER_S of its
    ETA, or has its booked window open now."""
    for delivery in active:
        if delivery.stage in OUT:
            return True, "on the way"
        if delivery.eta is not None and delivery.eta - COURIER_BEFORE_S <= now <= delivery.eta + COURIER_AFTER_S:
            return True, "close to its ETA"
        if delivery.window_start is not None and delivery.window_end is not None \
                and delivery.window_start <= now <= delivery.window_end:
            return True, "inside its window"
    return False, None


def parcel_plausible(parcel, now):
    """True when the courier of a parcel out for delivery may be at the door at `now`: from COURIER_BEFORE_S before its
    ETA until COURIER_AFTER_S after it, or, as a passed ETA was wrong, until its window has closed; without an ETA
    inside its window; both ends of a window are widened by PLAUSIBLE_WINDOW_MARGIN_S. With no times at all, in the
    house's PLAUSIBLE_HOURS."""
    start, end = parcel.window_start, parcel.window_end
    closes = end + PLAUSIBLE_WINDOW_MARGIN_S if end is not None else -math.inf
    if parcel.eta is not None:
        return parcel.eta - COURIER_BEFORE_S <= now <= max(parcel.eta + COURIER_AFTER_S, closes)
    if start is not None and end is not None:
        return start - PLAUSIBLE_WINDOW_MARGIN_S <= now <= closes
    return datetime.fromtimestamp(now, HOUSE_TZ).hour in PLAUSIBLE_HOURS


def door_courier(active, now):
    """The delivery a ring at the door most likely brings: the first food order while its courier is expected,
    else the first groceries, else the first parcel out for delivery whose courier is plausible now, one near its
    ETA before one with only a window or no time; None when no courier is expected."""
    food = [delivery for delivery in active if delivery.kind == "food"]
    if courier_expected(food, now)[0]:
        return food[0]
    out = [delivery for delivery in active if delivery.stage in OUT]
    groceries = [delivery for delivery in out if delivery.kind == "groceries"]
    parcels = [delivery for delivery in out if delivery.kind == "parcel" and parcel_plausible(delivery, now)]
    return next(iter(groceries + sorted(parcels, key=lambda parcel: parcel.eta is None)), None)


def clock(at, whole=False):
    """12-hour wall clock for speech: 5:56 PM, or with whole=True 4 PM for 16:00."""
    moment = datetime.fromtimestamp(at, HOUSE_TZ)
    hour = moment.hour % 12 or 12
    text = f"{hour}" if whole and moment.minute == 0 else f"{hour}:{moment.minute:02d}"
    return text + (" AM" if moment.hour < 12 else " PM")


def window_text(start, end, link="to"):
    if start is None or end is None:
        return None
    first, last = clock(start, whole=True), clock(end, whole=True)
    if first[-2:] == last[-2:]:
        first = first[:-3]
    return f"{first} {link} {last}"


def article(name):
    return "An" if name.startswith(tuple("AEIOU")) and not name.isupper() else "A"


def parcel_sentence(delivery, now):
    carrier = delivery.carrier or delivery.title
    parcel = f"{article(carrier)} {carrier} parcel"
    window = window_text(delivery.window_start, delivery.window_end, "and")
    when = None
    if delivery.eta is not None:
        when = f"around {clock(delivery.eta, whole=True)}"
    elif window:
        when = f"between {window}"
    if delivery.stage == "preparing":
        return f"{parcel} is expected {when or 'today'}."
    due = delivery.eta if delivery.eta is not None else delivery.window_end
    if due is not None and due <= now:
        return f"{parcel} should be there any moment now."
    return f"{parcel} is out for delivery" + (f", expected {when}." if when else ".")


def sentence(delivery, now):
    if delivery.kind == "parcel":
        return parcel_sentence(delivery, now)
    if delivery.source == "wolt":
        if delivery.stage == "preparing":
            text = f"{delivery.title} is still making it."
            return text + (f" Wolt expects it around {clock(delivery.eta)}." if delivery.eta is not None else "")
        if delivery.eta is None:
            return f"{delivery.title} is on the way."
        if delivery.eta <= now:
            return "It should be there any moment now."
        minutes = max(1, math.ceil((delivery.eta - now) / 60))
        wait = "a minute" if minutes == 1 else f"{minutes} minutes"
        return f"In about {wait}, around {clock(delivery.eta)}."
    if delivery.source == "nemlig":
        if delivery.stage == "preparing":
            window = window_text(delivery.window_start, delivery.window_end)
            return f"Nemlig is booked for {window}." if window else "Nemlig has an order coming."
        if delivery.eta is None:
            return "Nemlig is on the way."
        if delivery.eta <= now:
            return "Nemlig should be there any moment now."
        return f"Nemlig is on the way, around {clock(delivery.eta)}."
    return f"{delivery.title} is on the way."


def spoken(active, now):
    """The answer to "when is the food coming": the first food delivery if there is one, else the first of the rest."""
    if not active:
        return "There's no delivery on the way."
    active = sorted(active, key=lambda delivery: delivery.kind != "food")
    text = sentence(active[0], now)
    more = len(active) - 1
    if more and active[0].kind == "parcel":
        return f"{text[:-1]}, and {more} more."
    if more:
        text += " There's one more after that." if more == 1 else f" There are {more} more after that."
    return text


def snapshot(deliveries, now, incoming=()):
    """The published state and attributes for these deliveries and the aggregator's incoming parcels."""
    ordered = sorted(deliveries, key=sort_key)
    entries = [entry(delivery, now) for delivery in ordered]
    active = [delivery for delivery in ordered if delivery.stage in ACTIVE]
    expected, why = courier_expected(active, now)
    courier = door_courier(active, now)
    food = [delivery for delivery in active if delivery.kind == "food"]
    next_food = next((item for delivery, item in zip(ordered, entries)
                      if delivery.kind == "food" and delivery.stage in ACTIVE), None)
    if active:
        reason = f"{len(active)} active, next {active[0].title} {active[0].stage}; " + \
                 (f"courier expected: {why}" if expected else "no courier expected yet")
    else:
        reason = "no active delivery"
    return {"state": len(active),
            "attributes": {"friendly_name": "Home delivery", "icon": "mdi:truck-delivery", "deliveries": entries,
                           "upcoming": upcoming_parcels(incoming, {delivery.id for delivery in ordered}),
                           "next": entries[0] if active else None, "next_food": next_food,
                           "courier_expected": expected, "food_courier_expected": courier_expected(food, now)[0],
                           "door_courier_kind": courier.kind if courier else None,
                           "door_courier": next((item for delivery, item in zip(ordered, entries)
                                                 if delivery is courier), None),
                           "spoken": spoken(active, now), "reason": reason}}


def street_rings(full):
    """Ring time, in seconds since the epoch, of each street-door visit open in sensor.intercom_visit."""
    visits = attributes(full).get("visits")
    rings = []
    for visit in visits if isinstance(visits, list) else ():
        if isinstance(visit, dict) and visit.get("door") in STREET_DOORS:
            at = epoch(visit.get("ring_at"))
            if at is not None:
                rings.append(at)
    return rings


def refresh_source(deliveries, now, buttons):
    """The carrier whose refresh button a street ring calls for: the source of the door courier when that is a parcel
    out for delivery and the carrier has a button in `buttons`; None otherwise."""
    active = [delivery for delivery in sorted(deliveries, key=sort_key) if delivery.stage in ACTIVE]
    courier = door_courier(active, now)
    return courier.source if courier and courier.kind == "parcel" and courier.source in buttons else None


def refresh_delays(ring_at, now):
    """Whole seconds from now to each REFRESH_AFTER_S moment after the ring that is still ahead."""
    return [math.ceil(ring_at + after - now) for after in REFRESH_AFTER_S if ring_at + after > now]


def parcels_undelivered(deliveries, source):
    """True while some parcel of this carrier is neither delivered nor gone."""
    return any(delivery.kind == "parcel" and delivery.source == source and delivery.stage in ACTIVE
               for delivery in deliveries)


@dataclass(frozen=True)
class LandingWatch:
    """A carrier whose courier may be the one on the landing. `until` ends the watch: LANDING_WATCH_S after the
    sensor went on. `opened`: the apartment door opened meanwhile."""

    source: str
    carrier: str
    until: float
    opened: bool = False


def carrier_name(deliveries, source):
    """The carrier's own name for a parcel source, PostNord for postnord; the source itself when no parcel of it
    is known."""
    return next((delivery.carrier for delivery in deliveries if delivery.source == source and delivery.carrier), source)


def courier_plausible(parcels, now):
    """True when a carrier's courier may be at the door at `now`, going by its parcels out for delivery."""
    return any(parcel_plausible(parcel, now) for parcel in parcels)


def refresh_sources(deliveries, now, buttons):
    """The carriers whose refresh buttons someone on the landing calls for: every source in `buttons` with a parcel out
    for delivery and a courier courier_plausible finds plausible now, in the order of those parcels, since the courier
    may be any of theirs. Empty while the door courier is not a parcel: a food or groceries courier is then likelier."""
    active = [delivery for delivery in sorted(deliveries, key=sort_key) if delivery.stage in ACTIVE]
    courier = door_courier(active, now)
    if courier is None or courier.kind != "parcel":
        return []
    out = {}
    for delivery in active:
        if delivery.kind == "parcel" and delivery.stage in OUT and delivery.source in buttons:
            out.setdefault(delivery.source, []).append(delivery)
    return [source for source, parcels in out.items() if courier_plausible(parcels, now)]


def landing_couriers(deliveries, now, buttons, apartment_used_at):
    """[(source, carrier)] of the couriers someone arriving on the landing may be: the carriers refresh_sources names,
    unless the apartment door was opened or its doorbell rung less than APARTMENT_USED_S ago, when someone from the
    flat going out is likelier."""
    if apartment_used_at is not None and now - apartment_used_at < APARTMENT_USED_S:
        return []
    return [(source, carrier_name(deliveries, source)) for source in refresh_sources(deliveries, now, buttons)]


def landing_step(watches, event, now, couriers=()):
    """(watches, left) after one event at `now`, the watches being LandingWatch by source and those whose time is over
    dropped. The events are "arrived" (the landing sensor went on), "left" (it went off) and "opened" (the apartment
    door opened). "arrived" watches each of `couriers` ([(source, carrier)], see landing_couriers) for LANDING_WATCH_S,
    a carrier watched already being watched afresh. "left" ends every watch and returns them as `left`. "opened"
    marks every watch opened."""
    live = {source: watch for source, watch in watches.items() if now < watch.until}
    left = []
    if event == "arrived":
        for source, carrier in couriers:
            watch = live.get(source, LandingWatch(source, carrier, now))
            live[source] = replace(watch, until=now + LANDING_WATCH_S)
    elif event == "left":
        left, live = list(live.values()), {}
    elif event == "opened":
        live = {source: replace(watch, opened=True) for source, watch in live.items()}
    return live, left


def told_recently(told_at, source, now):
    """True while the carrier was told about less than TELL_AGAIN_AFTER_S ago; `told_at` is when, by source."""
    return source in told_at and now - told_at[source] < TELL_AGAIN_AFTER_S


def carrier_list(carriers):
    """The carrier names as speech: "Airmee", "Airmee or PostNord", "Airmee, PostNord or GLS"."""
    return ", ".join(carriers[:-1]) + (" or " if len(carriers) > 1 else "") + carriers[-1]


def parcel_outside_sentence(carrier):
    return f"Your {carrier} parcel is probably outside the door."


def ended_text(kind, stage, deliveries):
    """The timeline sentence for deliveries of one kind and source that reached `stage` together."""
    first = deliveries[0]
    if kind == "food":
        return f"Wolt order from {first.title} {stage}"
    if kind == "groceries":
        return "Nemlig groceries delivered" if stage == "delivered" else "Nemlig order cancelled"
    carrier = first.carrier or first.source
    titles = {delivery.title for delivery in deliveries}
    sender = f" from {first.title}" if len(titles) == 1 and first.title != carrier else ""
    if len(deliveries) == 1:
        return f"{carrier} parcel{sender} {stage}"
    return f"{len(deliveries)} {carrier} parcels{sender} {stage}"


def ended_rows(before, deliveries, told_at, now):
    """[(icon, text, audience)] for the timeline (audience None = everyone, see PUBLIC_KINDS): the deliveries that reached delivered or cancelled since the
    stages `before` ({id: stage} of the last refresh; None on the first, which reports nothing), one row
    per kind, source and stage. A parcel delivered within OUTSIDE_COVERS_S of its carrier being told
    "probably outside the door" (`told_at`, by source) already has its row."""
    if before is None:
        return []
    groups = {}
    for delivery in deliveries:
        if delivery.stage not in ENDED or before.get(delivery.id) == delivery.stage:
            continue
        told = told_at.get(delivery.source)
        if delivery.kind == "parcel" and told is not None and 0 <= now - told < OUTSIDE_COVERS_S:
            continue
        groups.setdefault((delivery.kind, delivery.source, delivery.stage), []).append(delivery)
    return [(DELIVERED_ICONS.get(kind, OUTSIDE_ICON) if stage == "delivered" else CANCELLED_ICON,
             ended_text(kind, stage, group), None if kind in PUBLIC_KINDS else "admin")
            for (kind, _, stage), group in groups.items()]


def notice_channel(owner_state, speakers_free):
    """How the owner is told: "speakers" while he is home and the speakers may speak, else "push"."""
    return "speakers" if owner_state == "home" and speakers_free else "push"


class HomeDelivery(hass.Hass):
    def initialize(self):
        args = self.args
        self._entity = args.get("entity", ENTITY)
        self._ledger = Ledger()
        self._listened = set()
        self._wolt = {}
        self._wolt_ok = True
        self._incoming = []
        self._out_on = {}
        self._stages = {}
        self._refreshed = False
        self._deliveries = []
        self._buttons = dict(args.get("refresh_buttons") or {})
        self._refreshed_rings = set()
        self._landing_watches = {}
        self._apartment_used_at = None
        self._told_at = {}
        self._nemlig = None
        self._nemlig_order = None
        self._nemlig_at = 0.0
        self._nemlig_next = 0.0
        self._nemlig_status = None
        user, password = args.get("nemlig_user"), args.get("nemlig_pass")
        if user and password:
            self._nemlig = NemligClient(user, password)
        else:
            self.log("No Nemlig login configured: Nemlig deliveries are not tracked", level="WARNING")
        self._readers = [self._read_wolt, self._read_nemlig, self._read_parcels]
        for entity_id in (PARCELS_INCOMING, PARCELS_DELIVERED):
            self.listen_state(self._on_change, entity_id, attribute="all")
        if self._buttons:
            self.listen_state(self._on_visit, INTERCOM_VISIT, attribute="all")
            if args.get("landing_entity"):
                self._owner_entity = args["owner_entity"]
                self._notify_target = args.get("notify_target", "mikkel")
                self.listen_state(self._on_landing, args["landing_entity"])
                self.listen_state(self._on_apartment_door, args["apartment_door_entity"])
                self.listen_state(self._on_apartment_doorbell, args["apartment_doorbell_entity"])
        self.run_every(self._on_tick, "now+5", TICK_S)
        self._refresh()

    def _on_tick(self, kwargs):
        self._poll_nemlig()
        self._refresh()

    def _on_change(self, entity, attribute, old, new, kwargs):
        self._refresh()

    def _on_visit(self, entity, attribute, old, new, kwargs):
        now = self.get_now().timestamp()
        self._refreshed_rings = {at for at in self._refreshed_rings if now - at < max(REFRESH_AFTER_S)}
        source = refresh_source(self._deliveries, now, self._buttons)
        if source is None:
            return
        for at in street_rings(new):
            if at not in self._refreshed_rings:
                self._refreshed_rings.add(at)
                for delay in refresh_delays(at, now):
                    self.run_in(self._press_refresh, delay, source=source, after="the courier rang")

    def _press_refresh(self, kwargs):
        source = kwargs["source"]
        if parcels_undelivered(self._deliveries, source):
            self.log(f"Refreshing {source} after {kwargs['after']}")
            self.call_service("button/press", entity_id=self._buttons[source])

    def _on_landing(self, entity, attribute, old, new, kwargs):
        now = self.get_now().timestamp()
        if new == "on":
            couriers = landing_couriers(self._deliveries, now, self._buttons, self._apartment_used_at)
            for _, carrier in couriers:
                self.log(f"Someone is on the landing while {carrier} has a parcel out for delivery")
            self._landing_watches, _ = landing_step(self._landing_watches, "arrived", now, couriers)
        elif new == "off":
            self._landing_watches, left = landing_step(self._landing_watches, "left", now)
            self._tell_parcels_outside(left, now)
            for watch in left:
                after = "someone left the landing"
                self._press_refresh({"source": watch.source, "after": after})
                for delay in REFRESH_AFTER_LANDING_S:
                    self.run_in(self._press_refresh, delay, source=watch.source, after=after)

    def _on_apartment_door(self, entity, attribute, old, new, kwargs):
        if new == "on":
            self._apartment_used_at = self.get_now().timestamp()
            self._landing_watches, _ = landing_step(self._landing_watches, "opened", self._apartment_used_at)

    def _on_apartment_doorbell(self, entity, attribute, old, new, kwargs):
        if new == "on":
            self._apartment_used_at = self.get_now().timestamp()

    def _tell_parcels_outside(self, watches, now):
        carriers = []
        for watch in watches:
            if watch.opened:
                self.log(f"The apartment door opened while the {watch.carrier} courier may have been on the landing: "
                         "handed over, not announced")
            elif told_recently(self._told_at, watch.source, now):
                self.log(f"The {watch.carrier} parcel is probably outside the door, not announced again within "
                         f"{TELL_AGAIN_AFTER_S // 60} minutes")
            else:
                self._told_at[watch.source] = now
                carriers.append(watch.carrier)
        if carriers:
            names = carrier_list(carriers)
            self._report(OUTSIDE_ICON, f"{names} parcel probably outside the door")
            try:
                self._tell_owner(names)
            except Exception as error:
                self.log(f"Telling the owner about the {names} parcel failed: {error}", level="WARNING")

    def _report(self, icon, text, audience="admin"):
        try:
            data = {"text": text, "icon": icon}
            if audience:
                data["audience"] = audience
            self.fire_event(FEED_EVENT, **data)
        except Exception as error:
            self.log(f"house_events report failed: {error}", level="WARNING")

    def _tell_owner(self, carrier):
        speakers = self.get_app(SPEAKERS_APP)
        free = speakers is not None and not speakers.in_quiet_hours()
        channel = notice_channel(self.get_state(self._owner_entity), free)
        self.log(f"{article(carrier)} {carrier} parcel is probably outside the door: telling the owner via {channel}")
        if channel == "speakers":
            self.submit_to_executor(speakers.notify, message=parcel_outside_sentence(carrier))
            return
        phone = self.get_app(PHONE_APP)
        if phone is None:
            self.log("MobileNotifier is not running: the parcel push is not sent", level="WARNING")
            return
        self.create_task(phone.notify(title=PARCEL_PUSH_TITLE, message=parcel_outside_sentence(carrier),
                                      target=self._notify_target))

    def _refresh(self):
        now = self.get_now().timestamp()
        observed = []
        for read in self._readers:
            observed.extend(read(now))
        deliveries = self._ledger.update(observed, now)
        self._deliveries = deliveries
        stages = {delivery.id: delivery.stage for delivery in deliveries}
        for id_, stage in stages.items():
            if self._stages.get(id_) != stage:
                self.log(f"{id_}: {self._stages.get(id_, 'new')} -> {stage}")
        for icon, text, audience in ended_rows(self._stages if self._refreshed else None, deliveries, self._told_at, now):
            self._report(icon, text, audience)
        self._stages = stages
        self._refreshed = True
        published = snapshot(deliveries, now, self._incoming)
        self.set_state(self._entity, state=str(published["state"]), attributes=published["attributes"], replace=True)

    def _read_wolt(self, now):
        try:
            self._wolt = wolt_states(self.render_template(WOLT_SENSORS))
        except Exception as error:
            if self._wolt_ok:
                self.log(f"Wolt sensors unreadable, keeping the last read: {type(error).__name__}", level="WARNING")
            self._wolt_ok = False
        else:
            if not self._wolt_ok:
                self.log("Wolt sensors readable again")
            self._wolt_ok = True
        for entity_id, full in self._wolt.items():
            if not entity_id.startswith(WOLT_DELIVERY):
                continue
            if wolt_home_flag(full) is False:
                self._ledger.discard(f"wolt:{entity_id[len(WOLT_DELIVERY):]}")
            if entity_id not in self._listened:
                self._listened.add(entity_id)
                self.listen_state(self._on_change, entity_id, attribute="all")
        return wolt_deliveries(self._wolt)

    def _read_nemlig(self, now):
        if now - self._nemlig_at > NEMLIG_MAX_AGE_S:
            return []
        delivery = nemlig_delivery(self._nemlig_order, now)
        return [delivery] if delivery else []

    def _read_parcels(self, now):
        lists = []
        for entity_id in (PARCELS_INCOMING, PARCELS_DELIVERED):
            parcels = attributes(self.get_state(entity_id, attribute="all")).get("parcels")
            lists.append(parcels if isinstance(parcels, list) else [])
        lists = still_out(without_amazon_copies(lists), self._out_on, now)
        self._incoming = lists[0]
        sensors = self.get_state("sensor")
        return parcel_deliveries(lists, now, airmee_etas(sensors if isinstance(sensors, dict) else {}))

    def _poll_nemlig(self):
        now = self.get_now().timestamp()
        if self._nemlig is None or now < self._nemlig_next:
            return
        self._nemlig_next = now + NEMLIG_GUARD_S
        self.submit_to_executor(poll_nemlig, self._nemlig, callback=self._on_nemlig)

    def _on_nemlig(self, result=None, **kwargs):
        now = self.get_now().timestamp()
        result = result if isinstance(result, dict) else {}
        if result.get("ok"):
            order = result.get("order")
            status = order.get("orderStatus") if isinstance(order, dict) else None
            if status != self._nemlig_status:
                self.log(f"Nemlig order status: {self._nemlig_status} -> {status}")
                self._nemlig_status = status
            self._nemlig_order, self._nemlig_at = order, now
            self._nemlig_next = now + nemlig_poll_s(order, now)
        else:
            self.log(f"Nemlig poll failed: {result.get('error', 'no result')}", level="WARNING")
            self._nemlig_next = now + (NEMLIG_AUTH_RETRY_S if result.get("auth") else NEMLIG_RETRY_S)
        self._refresh()
