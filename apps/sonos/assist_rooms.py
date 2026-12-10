"""Room-local music controls for Assist satellites.

satellites maps Assist satellite entities to HA areas for listening and processing.
activity_sensors maps each additional sensor and its busy states to one or more areas.
speakers maps areas to Music Assistant players, and duck_hosts maps areas to the
Sonos local API host. sonos lists all players that could coordinate a radio group.
Each state change while a room is busy ducks its
speaker through Sonos's own duck if Music Assistant says it is playing, which also
catches music that starts mid-conversation, and renews a duck already held; Sonos lifts
a duck itself after DUCK_MS. A held duck is lifted once its room has been quiet for
QUIET_S, which bridges the gap between an answer and a follow-up turn. Nothing is muted,
no volume is written and ducking never pauses a group. Only ducks made here are lifted;
a request that fails is logged and owns nothing.

Intent events carry area_id. assist_music_here joins the oldest playing music
group. It can return a correlated result when given a request ID. assist_music_leave
requests unjoin when grouped, otherwise pauses a playing speaker. assist_radio
switches the first room's existing group to radio by starting it on the coordinator.
Its area_id may name several rooms (a list or a comma separated string). Any
requested rooms outside the group join it RADIO_JOIN_S later.
assist_music_everywhere reuses playing music before it tries to start anything.
Group requests use GroupManager's custom events. Unknown areas warn and do nothing;
satellites without a configured room speaker are ignored.

assist_music_group carries mode (join, move, only, ungroup or remove), source_area and
target_areas (area ids as a list or a comma separated string; a multi-room phrase such as the
family room is several ids). The family zone (kitchen, dining room, living room, plus the
rooftop speaker while docked) is one room: GroupManager's auto-group pulls a lone family room
back, so naming one family room in any mode means the whole zone, except while a family
speaker plays TV audio or auto-group is switched off. Join takes the first playing room among
the named sources and then the targets as the music source, so "group A with B" works
whichever of them plays, and every other named room joins the group that source plays in,
through its leader. Move only accepts a named source: the targets join first, then the source
rooms that are not also targets leave once all targets show in their group, which keeps the
music going on the targets. Only leaves the music in exactly the target rooms: the group of
the first playing target, else of the first playing room, gains the missing targets and then
loses its other rooms the way a move does; other groups keep playing. Ungroup unjoins every
speaker that follows a leader, so the music keeps playing on the leaders; speakers grouped
inside the zone stay together. Remove unjoins the named source rooms from their groups,
leaders last, and leaves the other rooms playing. Except for ungroup and remove, nothing
playing means nothing happens. Only rooms listed in speakers take part, which keeps rooms
that voice never groups out of it.
"""

import json
import ssl
import urllib.request
from datetime import datetime, timezone

import appdaemon.plugins.hass.hassapi as hass  # type: ignore

from assist_my_music import FAMILY_AREAS

MOVE_POLL_S = 1
MOVE_GIVE_UP_S = 15
# The public key aiosonos and Home Assistant send to the speaker's local API.
SONOS_LOCAL_KEY = "123e4567-e89b-12d3-a456-426655440000"
QUIET_S = 2
RADIO_JOIN_S = 2
MUSIC_START_POLL_S = 1
MUSIC_START_GIVE_UP_S = 15
# Sonos lifts a duck itself after this; every busy edge renews it.
DUCK_MS = 60000


def _attributes(state):
    attrs = (state or {}).get("attributes")
    return attrs if isinstance(attrs, dict) else {}


def sonos_duck(host, duck):
    """Duck a speaker through its local API, or lift the duck.

    Blocking, with a 2 s socket timeout. The speaker's certificate is self-signed, so it
    is not verified.
    """
    body = {"durationMillis": DUCK_MS} if duck else {}
    request = urllib.request.Request(
        f"https://{host}:1443/api/v1/players/local/playerVolume/{'duck' if duck else 'unduck'}",
        data=json.dumps(body).encode(), method="POST",
        headers={"X-Sonos-Api-Key": SONOS_LOCAL_KEY, "Content-Type": "application/json"})
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(request, context=context, timeout=2):
        pass


def intent_actions(event_name, speaker, state, *, playing_group=None):
    """Decide services and group requests without changing the supplied states."""
    if not speaker:
        return []
    playback = (state or {}).get("state")
    members = _attributes(state).get("group_members") or []
    grouped = len(members) > 1
    unjoin = {"event": "request_sonos_group_unjoin", "data": {"entity_id": speaker}}
    if event_name == "assist_music_here":
        if playing_group is None:
            return []
        leader, members = playing_group
        return [] if speaker in members else [_join(leader, speaker)]
    if event_name == "assist_music_leave":
        if grouped:
            return [unjoin]
        if playback == "playing":
            return [{"service": "media_player/media_pause", "data": {"entity_id": speaker}}]
    return []


def _play_radio(speaker, radio):
    return {"service": "media_player/play_media",
            "data": {"entity_id": speaker, "media_content_id": radio,
                     "media_content_type": "music"}}


def _playing(state):
    return (state or {}).get("state") == "playing"


def _plays_tv_audio(state):
    attrs = _attributes(state)
    content = str(attrs.get("media_content_id") or "")
    return (attrs.get("app_id") == "tv" or attrs.get("source") == "TV"
            or content.startswith(("homeTheater", "x-sonos-htastream")))


def _playback_time(value, now):
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at if at <= now else None


def _ongoing_start(row, now):
    if isinstance(row, dict) and not row.get("stopped_at"):
        return _playback_time(row.get("started_at"), now)
    return None


def _group_started(leader, members, states, sessions, now):
    leader_record = sessions.get(leader)
    start = _ongoing_start(leader_record, now)
    if start is not None:
        return start
    stopped = (_playback_time(leader_record.get("stopped_at"), now)
               if isinstance(leader_record, dict) else None)
    changed = _playback_time(states[leader].get("last_changed"), now)
    # A follower can retain a previous queue's record until attribution settles.
    # Use a unique plausible start from playing followers only when the leader has no record.
    follower_starts = {
        start for member in members if member != leader and _playing(states.get(member))
        if (start := _ongoing_start(sessions.get(member), now)) is not None
        and (stopped is None or start > stopped)
        and (changed is None or start <= changed)
    }
    return next(iter(follower_starts)) if len(follower_starts) == 1 else changed


def _group_of(speaker, state):
    """Leader and members of the group a speaker is in; a solo speaker leads itself."""
    raw = _attributes(state).get("group_members")
    members = [m for m in raw if isinstance(m, str)] if isinstance(raw, list) else []
    return (members[0], members) if len(members) > 1 else (speaker, [speaker])


def _join(master, speaker):
    return {"event": "request_sonos_group_join",
            "data": {"master_entity_id": master, "slave_entity_id": speaker}}


def _unjoin(speaker):
    return {"event": "request_sonos_group_unjoin", "data": {"entity_id": speaker}}


def group_actions(mode, sources, targets, states, zone=()):
    """Decide the group requests for one grouping voice request from player snapshots.

    Join: the first playing speaker among the named sources, then the targets, is the
    music source; every other named speaker not already in its group joins the group's
    leader. Move: only a named source can be the music source and only the targets join
    (the source leaves later, see move_leave_actions). Ungroup: every speaker that
    follows a leader leaves, so the leaders keep playing, except followers whose leader is
    in the zone (auto-group would regroup them). Remove: the named source rooms
    that are in a group leave it, leaders last, so the other rooms keep playing. Nothing
    playing gives nothing for join and move.
    """
    if mode == "ungroup":
        leaders = {speaker: _group_of(speaker, state)[0] for speaker, state in states.items()}
        return [_unjoin(speaker) for speaker, leader in leaders.items()
                if leader != speaker and not (speaker in zone and leader in zone)]
    if mode == "remove":
        leaving = [s for s in sources if len(_group_of(s, states[s])[1]) > 1]
        return [_unjoin(s) for s in sorted(leaving, key=lambda s: _group_of(s, states[s])[0] == s)]
    if mode not in ("join", "move"):
        return []
    named = list(dict.fromkeys(sources if mode == "move" else sources + targets))
    source = next((s for s in named if _playing(states.get(s))), None)
    if source is None:
        return []
    master, members = _group_of(source, states[source])
    joiners = named if mode == "join" else [t for t in dict.fromkeys(targets) if t not in sources]
    return [_join(master, s) for s in joiners if s != source and s not in members]


def only_plan(targets, states):
    """Turn "music only in the targets" into a join or a move.

    Returns (mode, sources): the rooms of the chosen group outside the targets move away,
    or, when there are none, the playing room is the source the targets join. Nothing
    playing gives (None, []).
    """
    playing = [s for s in dict.fromkeys(targets) if _playing(states.get(s))]
    playing += [s for s in states if _playing(states.get(s))]
    if not playing:
        return None, []
    _, members = _group_of(playing[0], states[playing[0]])
    outside = [m for m in members if m in states and m not in targets]
    return ("move", outside) if outside else ("join", [playing[0]])


def move_leave_actions(sources, targets, states):
    """Unjoin the moved-from rooms once every target shows in their group.

    Returns None while a target is still missing, so the caller can look again later;
    the leader goes last so the group keeps its music while leadership passes on.
    """
    source = next((s for s in dict.fromkeys(sources) if _playing(states.get(s))), None)
    moved = [t for t in dict.fromkeys(targets) if t not in sources]
    if source is None or not moved:
        return []
    leader, members = _group_of(source, states[source])
    if any(t not in members for t in moved):
        return None
    leavers = [s for s in dict.fromkeys(sources) if s in members and s not in targets]
    return [_unjoin(s) for s in sorted(leavers, key=lambda s: s == leader)]


class AssistRooms(hass.Hass):
    def initialize(self):
        self.speakers = self.args.get("speakers", {})
        self.sonos = self.args.get("sonos", list(self.speakers.values()))
        self.duck_hosts = self.args.get("duck_hosts", {})
        self.master_select = self.args.get("master_select", "input_select.sonos_master_speaker")
        self.sessions_sensor = self.args.get("sessions_sensor", "sensor.music_sessions")
        self.radio = self.args.get("radio", "dr_podcasts://radio/p3")
        self._activity = {
            entity: ((area,), ("listening", "processing"))
            for entity, area in self.args.get("satellites", {}).items()
        }
        # Legacy unscoped answer sensors continue to apply to every configured duck room.
        self._activity.update({
            entity: (tuple(self.duck_hosts), ("on",))
            for entity in self.args.get("answer_sensors", [])
        })
        self._activity.update({
            item["entity"]: (tuple(item["areas"]) if "areas" in item else (item["area"],),
                             tuple(item["states"]))
            for item in self.args.get("activity_sensors", [])
        })
        self._ducked = set()
        self._gen = {}
        self._music_start_generation = 0

        self._seen = {entity: self.get_state(entity) for entity in self._activity}
        for entity in self._activity:
            self.listen_state(self._on_state, entity)
        for event in ("assist_music_here", "assist_music_leave", "assist_radio"):
            self.listen_event(self._on_intent, event)
        self.listen_event(self._on_group_intent, "assist_music_group")
        self.listen_event(self._on_music_everywhere, "assist_music_everywhere")

    def _read(self, entity):
        state = self.get_state(entity, attribute="all")
        return state if isinstance(state, dict) else {}

    def _radio_group(self, speaker, states=None):
        """Use the coordinator's group list, as the dashboard does."""
        if states is None:
            states = self.get_state("media_player") or {}
        for candidate in self.sonos:
            raw = _attributes(states.get(candidate)).get("group_members")
            if not isinstance(raw, list):
                continue
            members = [member for member in raw if isinstance(member, str) and member]
            if len(members) > 1 and members[0] == candidate and speaker in members:
                return candidate, members
        return speaker, [speaker]

    def _oldest_playing_group(self, origin, states, groups=None):
        speakers = set(self.speakers.values())
        if groups is None:
            groups = {
                leader: members for speaker in speakers
                for leader, members in (self._radio_group(speaker, states),)
                if leader in speakers
            }
        playing = [(leader, members) for leader, members in groups.items()
                   if _playing(states.get(leader))
                   and not _plays_tv_audio(states.get(leader))]
        if not playing:
            return None
        sessions = self.get_state(self.sessions_sensor, attribute="rooms")
        sessions = sessions if isinstance(sessions, dict) else {}
        now = datetime.now(timezone.utc)

        def rank(group):
            leader, members = group
            start = _group_started(leader, speakers.intersection(members), states, sessions, now)
            return (start is None, start or now, origin not in members, leader)

        return min(playing, key=rank)

    def _on_state(self, entity, attribute, old, new, kwargs):
        if old == new:
            return
        self._seen[entity] = new
        areas, _ = self._activity[entity]
        for area in areas:
            speaker = self.speakers.get(area)
            if not speaker:
                continue
            self._gen[area] = self._gen.get(area, 0) + 1
            if self._busy(area):
                if self.get_state(speaker) == "playing" and self._send(area, True):
                    if area not in self._ducked:
                        self._ducked.add(area)
                        self.log(f"Ducked {speaker} for assist ({area})", level="INFO")
            elif area in self._ducked:
                self.run_in(self._on_quiet, QUIET_S, area=area, generation=self._gen[area])

    def _busy(self, area):
        return any(area in rooms and self._seen.get(entity) in states
                   for entity, (rooms, states) in self._activity.items())

    def _on_quiet(self, kwargs):
        area = kwargs["area"]
        if kwargs["generation"] != self._gen.get(area) or area not in self._ducked:
            return
        self._ducked.discard(area)
        if self._send(area, False):
            self.log(f"Unducked {self.speakers[area]} ({area})", level="INFO")

    def _send(self, area, duck):
        host = self.duck_hosts.get(area)
        if not host:
            return False
        try:
            sonos_duck(host, duck)
        except Exception as error:
            self.log(f"Sonos {'duck' if duck else 'unduck'} of {self.speakers[area]} failed "
                     f"({area}): {type(error).__name__}: {error}", level="WARNING")
            return False
        return True

    def _on_intent(self, event_name, data, kwargs):
        area = data.get("area_id")
        if event_name == "assist_radio":
            speakers = self._group_speakers(area, event_name)
            if not speakers:
                self.log(f"{event_name}: no speaker configured for area {area!r}", level="WARNING")
                return
            leader, members = self._radio_group(speakers[0])
            actions = [_play_radio(leader, self.radio)]
            actions.extend(dict(_join(leader, speaker), delay=RADIO_JOIN_S)
                           for speaker in speakers[1:] if speaker not in members)
            self._run_actions(area, actions)
            return
        speaker = self.speakers.get(area) if isinstance(area, str) else None
        if not speaker:
            self.log(f"{event_name}: no speaker configured for area {area!r}", level="WARNING")
            if event_name == "assist_music_here" and (request := data.get("request")):
                self.fire_event("assist_music_here_result", request=request, status="unknown_room")
            return
        if event_name == "assist_music_here":
            states = self.get_state("media_player") or {}
            playing_group = self._oldest_playing_group(speaker, states)
            actions = intent_actions(event_name, speaker, None, playing_group=playing_group)
            self._run_actions(area, actions)
            if request := data.get("request"):
                status = "nothing_playing" if playing_group is None else (
                    "requested" if actions else "already"
                )
                self.fire_event("assist_music_here_result", request=request, status=status)
            return
        self._run_actions(area, intent_actions(event_name, speaker, self._read(speaker)))

    def _on_music_everywhere(self, event_name, data, kwargs):
        area = data.get("area_id")
        targets = self._group_speakers(data.get("target_areas"), event_name)
        if not targets:
            self.log(f"{event_name}: no target speakers", level="WARNING")
            return
        self._music_start_generation += 1
        origin = self.speakers.get(area) if isinstance(area, str) else None
        master = self.get_state(self.master_select, attribute="master_entity_id")
        preferred = [speaker for speaker in (origin, master) if speaker in targets]
        states = self.get_state("media_player") or {}
        groups = [self._radio_group(speaker, states)
                  for speaker in dict.fromkeys(preferred + targets)]

        playing_group = self._oldest_playing_group(origin, states, dict(groups))
        if playing_group is None:
            playing_group = self._oldest_playing_group(origin, states)
        if playing_group:
            leader, members = playing_group
            self._join_music_targets(leader, members, targets)
            return
        if data.get("join_only") is True:
            return

        # A new start or resume must stay inside the explicitly requested rooms.
        source = next((leader for leader, members in groups
                       if all(member in targets for member in members)
                       and states.get(leader, {}).get("state") in ("idle", "paused", "off")), None)
        if source is None:
            self.log(f"{event_name}: no in-scope speaker group to start radio", level="WARNING")
            return
        origin_leader = groups[0][0] if origin in targets else None
        if source == origin_leader and states[source]["state"] == "paused":
            action = {"service": "media_player/media_play", "data": {"entity_id": source}}
        else:
            action = _play_radio(source, self.radio)
        self._run_actions("music everywhere", [action])
        self.run_in(self._join_started_music, MUSIC_START_POLL_S, source=source,
                    targets=targets, generation=self._music_start_generation,
                    waited=MUSIC_START_POLL_S)

    def _join_started_music(self, kwargs):
        if kwargs["generation"] != self._music_start_generation:
            return
        states = self.get_state("media_player") or {}
        leader, members = self._radio_group(kwargs["source"], states)
        if leader in kwargs["targets"] and _playing(states.get(leader)):
            self._join_music_targets(leader, members, kwargs["targets"])
        elif kwargs["waited"] < MUSIC_START_GIVE_UP_S:
            self.run_in(self._join_started_music, MUSIC_START_POLL_S,
                        **dict(kwargs, waited=kwargs["waited"] + MUSIC_START_POLL_S))
        else:
            self.log("assist_music_everywhere: playback did not become visible", level="WARNING")

    def _join_music_targets(self, leader, members, targets):
        self._run_actions("music everywhere", [_join(leader, speaker) for speaker in targets
                                               if speaker != leader and speaker not in members])

    def _group_speakers(self, areas, event_name="assist_music_group"):
        if isinstance(areas, str):
            areas = areas.split(",")
        speakers = []
        for area in areas if isinstance(areas, list) else []:
            area = area.strip() if isinstance(area, str) else area
            if not area:
                continue
            speaker = self.speakers.get(area)
            if speaker:
                speakers.append(speaker)
            else:
                self.log(f"{event_name}: no speaker configured for area {area!r}",
                         level="WARNING")
        return list(dict.fromkeys(speakers))

    def _family_zone(self):
        """Speakers that auto-group keeps together: the family rooms plus the rooftop speaker
        while docked. Empty while a family room plays TV audio or auto-group is switched off."""
        family = [self.speakers[area] for area in FAMILY_AREAS]
        if (self.get_state("input_boolean.family_zone_auto_group_music") == "off"
                or any(_plays_tv_audio(self._read(f)) for f in family)):
            return []
        return family + self._docked_rooftop()

    def _docked_rooftop(self):
        docked = self.get_state("binary_sensor.rooftop_charging") == "on"
        return [self.speakers["rooftop"]] if docked else []

    def _with_family_zone(self, rooms):
        """The family zone is one room: auto-group pulls a lone family room back, so a named
        family room means the whole zone. Naming every family room also takes the docked
        rooftop speaker, whatever auto-group or the TV is doing."""
        family = [self.speakers[area] for area in FAMILY_AREAS]
        if not any(f in rooms for f in family):
            return rooms
        rooms = rooms + self._family_zone()
        if all(f in rooms for f in family):
            rooms = rooms + self._docked_rooftop()
        return list(dict.fromkeys(rooms))

    def _on_group_intent(self, event_name, data, kwargs):
        mode = data.get("mode")
        if mode not in ("join", "move", "only", "ungroup", "remove"):
            self.log(f"{event_name}: unknown mode {mode!r}", level="WARNING")
            return
        sources = self._group_speakers(data.get("source_area"))
        targets = self._group_speakers(data.get("target_areas"))
        sources = self._with_family_zone(sources)
        targets = self._with_family_zone(targets)
        involved = list(self.speakers.values()) if mode in ("only", "ungroup") else sources + targets
        states = {entity: self._read(entity) for entity in dict.fromkeys(involved)}
        if mode == "only":
            mode, sources = only_plan(targets, states)
            if mode is None:
                self.log(f"{event_name} only: nothing is playing", level="INFO")
                return
        zone = self._family_zone() if mode == "ungroup" else ()
        actions = group_actions(mode, sources, targets, states, zone=zone)
        if not actions and mode != "move":
            self.log(f"{event_name} {mode}: nothing to do", level="INFO")
        self._run_actions("group", actions)
        if mode == "move":
            self._finish_move({"sources": sources, "targets": targets, "waited": 0})

    def _finish_move(self, kwargs):
        sources, targets, waited = kwargs["sources"], kwargs["targets"], kwargs["waited"]
        actions = move_leave_actions(sources, targets,
                                     {entity: self._read(entity) for entity in sources})
        if actions is not None:
            if not actions:
                self.log("assist_music_group move: nothing to do", level="INFO")
            self._run_actions("group", actions)
        elif waited < MOVE_GIVE_UP_S:
            self.run_in(self._finish_move, MOVE_POLL_S, sources=sources, targets=targets,
                        waited=waited + MOVE_POLL_S)
        else:
            self.log("assist_music_group move: targets never joined, source keeps playing",
                     level="WARNING")

    def _run_actions(self, area, actions):
        for action in actions:
            if action.get("delay"):
                delayed = {key: value for key, value in action.items() if key != "delay"}
                self.run_in(self._run_delayed_action, action["delay"], area=area, action=delayed)
                continue
            data = action["data"]
            if "event" in action:
                self.fire_event(action["event"], **data)
                if action["event"] == "request_sonos_group_join":
                    message = f"Joining {data['slave_entity_id']} to {data['master_entity_id']}"
                else:
                    message = f"Leaving group for {data['entity_id']}"
            else:
                service = action["service"]
                self.call_service(service, **data)
                speaker = data["entity_id"]
                if service == "media_player/play_media":
                    message = f"Started radio on {speaker}"
                elif service == "media_player/media_play":
                    message = f"Resumed {speaker}"
                else:
                    message = f"Paused {speaker}"
            self.log(f"{message} for assist ({area})", level="INFO")

    def _run_delayed_action(self, kwargs):
        self._run_actions(kwargs["area"], [kwargs["action"]])
