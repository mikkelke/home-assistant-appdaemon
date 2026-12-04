"""Editable cycle recipients for the dryer and dishwasher monitors."""

import json
import uuid

import feedback_io
from cycle_store import parse_utc

OWNERS = ("mikkel", "kristine", "claudia")
ACTIVE_STATES = ("Running", "Paused")
EDITABLE_STATES = (*ACTIVE_STATES, "Unemptied")
OWNED_STATES = (*EDITABLE_STATES, "Emptied")
CYCLE_ID = "cycle_owner_cycle_id"
OWNER = "cycle_owner"
REQUEST_ID = "cycle_owner_request_id"
REVISION = "cycle_owner_revision"
TOKEN_PREFIX = "cycle-"


class ApplianceOwnerMixin:
    """Keep the recipient alongside the monitor's existing cycle ID and durable snapshot.

    Monitors call the restore hook before their first HA publish, start a new ID
    with a genuine new load, and attach this data when they write feedback. The
    owner event runs on the same pinned thread as their transitions.
    """

    @staticmethod
    def _read_cycle_owner(data, cycle_id):
        if not isinstance(data, dict) or data.get(CYCLE_ID) != cycle_id:
            return {}
        owner, request_id, revision = (data.get(key) for key in (OWNER, REQUEST_ID, REVISION))
        if owner not in OWNERS or type(revision) is not int or revision < 1:
            return {}
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 64:
            return {}
        return {CYCLE_ID: cycle_id, OWNER: owner, REQUEST_ID: request_id, REVISION: revision}

    def _current_cycle_owner(self):
        selection = getattr(self, "_cycle_owner_selection", {})
        return selection if selection.get(CYCLE_ID) == self._cycle_owner_token() else {}

    def _cycle_owner_token(self):
        cycle_id = getattr(self, "cycle_id", None)
        return f"{TOKEN_PREFIX}{cycle_id}" if cycle_id else ""

    def _start_cycle_owner(self):
        self.cycle_id = str(uuid.uuid4())
        self._cycle_owner_selection = {}

    def _restore_cycle_owner(self, boot_full, store, *, store_start_key):
        if self.state not in OWNED_STATES:
            return
        attrs = (boot_full.get("attributes") or {}) if boot_full else {}
        store = store or {}
        token = attrs.get(CYCLE_ID)
        live_id = token.removeprefix(TOKEN_PREFIX) if isinstance(token, str) and token.startswith(TOKEN_PREFIX) else ""
        stored_id = store.get("cycle_id")
        allowed = ACTIVE_STATES if self.state in ACTIVE_STATES else (self.state,)
        store_matches = store.get("state") in allowed
        if store_matches and boot_full:
            if live_id:
                store_matches = live_id == stored_id
            else:
                if self.state in ACTIVE_STATES:
                    live_at = parse_utc(attrs.get("cycle_start_time"))
                    stored_at = parse_utc(store.get(store_start_key))
                else:
                    live_at = parse_utc(attrs.get("state_since") or boot_full.get("last_changed"))
                    stored_at = parse_utc(store.get("state_since"))
                store_matches = live_at is not None and live_at == stored_at

        self.cycle_id = live_id or (stored_id if store_matches else None) or str(uuid.uuid4())
        candidates = [attrs]
        if store_matches:
            candidates.append(store.get("owner_selection"))
        if self.state == "Unemptied":
            _, record = self._find_cycle_owner_feedback()
            candidates.append(record)
        self._cycle_owner_selection = max(
            (self._read_cycle_owner(candidate, self._cycle_owner_token()) for candidate in candidates),
            key=lambda selection: selection.get(REVISION, 0),
        )

    def _build_cycle_store_payload(self, state):
        payload = super()._build_cycle_store_payload(state)
        selection = self._current_cycle_owner()
        if selection and state in OWNED_STATES:
            payload["owner_selection"] = selection
        return payload

    def _set_state_entity(self, *, _store_only=False, **kwargs):
        token = self._cycle_owner_token()
        if not _store_only and token:
            state = kwargs.get("state") or getattr(self, "state", None)
            owned = state in OWNED_STATES
            selection = self._current_cycle_owner() if owned else {}
            kwargs["attributes"] = {
                **(kwargs.get("attributes") or {}),
                CYCLE_ID: token if owned else "",
                OWNER: selection.get(OWNER, ""),
                REQUEST_ID: selection.get(REQUEST_ID, ""),
                REVISION: selection.get(REVISION, 0),
            }
        return super()._set_state_entity(_store_only=_store_only, **kwargs)

    def _cycle_owner_feedback(self):
        token = self._cycle_owner_token()
        return {CYCLE_ID: token, **self._current_cycle_owner()} if token else {}

    def _find_cycle_owner_feedback(self):
        """Find the cycle by ID, or bind an unambiguous legacy record at finish time."""
        try:
            with open(self.feedback_file, encoding="utf-8") as file:
                history = json.load(file)
            records = history.get("cycles", [])
            token = self._cycle_owner_token()
            matches = [record for record in records if record.get(CYCLE_ID) == token]
            if matches:
                return history, matches[-1]
            legacy = []
            if self.state_since is not None:
                for record in records:
                    saved_at = parse_utc(record.get("ts"))
                    if (
                        saved_at is not None
                        and abs((self.state_since - saved_at).total_seconds()) <= 2
                        and not record.get(CYCLE_ID)
                        and not record.get("emptied_ts")
                    ):
                        legacy.append(record)
            return history, legacy[0] if len(legacy) == 1 else None
        except FileNotFoundError:
            return {}, None
        except (OSError, ValueError, TypeError, AttributeError) as error:
            self.log(f"Could not read appliance feedback for owner selection: {error}", level="WARNING")
            return None, None

    def _on_set_cycle_owner(self, event_name, data, kwargs):
        if not isinstance(data, dict) or self.state not in EDITABLE_STATES:
            return
        cycle_id = data.get("cycle_id")
        owner, request_id, revision = (data.get(key) for key in ("owner", "request_id", "revision"))
        if (
            not isinstance(cycle_id, str)
            or not cycle_id
            or cycle_id != self._cycle_owner_token()
            or owner not in OWNERS
            or not isinstance(request_id, str)
            or not 1 <= len(request_id) <= 64
            or type(revision) is not int
            or revision < 0
        ):
            return
        previous = self._current_cycle_owner()
        current_revision = previous.get(REVISION, 0)
        if request_id == previous.get(REQUEST_ID):
            if owner == previous.get(OWNER) and revision + 1 == current_revision:
                self._set_state_entity(state=self.state)
            return
        if revision != current_revision:
            return

        selection = {CYCLE_ID: cycle_id, OWNER: owner, REQUEST_ID: request_id, REVISION: revision + 1}
        record = None
        if self.state == "Unemptied":
            history, record = self._find_cycle_owner_feedback()
            if history is None:
                return
            if record is not None:
                record.update(selection)
                try:
                    feedback_io.write_json(self.feedback_file, history)
                except OSError as error:
                    self.log(f"Could not save completed appliance owner: {error}", level="WARNING")
                    return

        self._cycle_owner_selection = selection
        if record is None and not self._save_cycle_state(force=True):
            self._cycle_owner_selection = previous
            return
        self._set_state_entity(state=self.state)

    def _cycle_owner_notification_target(self, fallback):
        owner = self._current_cycle_owner().get(OWNER) or (getattr(self, "_cycle_actor", None) or {}).get("person")
        return [owner] if owner in OWNERS else fallback
