"""Resolve a voice request to one Spotify recording before changing the room's queue."""
import re
import unicodedata

TRACK_ID = re.compile(r"(?:spotify:track:|spotify(?:--[\w-]+)?://track/|https://open\.spotify\.com/track/)([a-zA-Z0-9]{22})(?:\?.*)?$")
RECENT_LIMIT = 48  # HA Spotify's current_user_saved_tracks browse action
DISPLAY_LIMIT = 5


def spotify_uri(value):
    match = TRACK_ID.fullmatch(str(value or ""))
    return "spotify:track:" + match[1] if match else ""


def words(text):
    text = unicodedata.normalize("NFKD", str(text).casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in text if not unicodedata.combining(c))))


def select_tracks(tracks, query, action):
    """Only an exact unique recording can be played. Keep Spotify's order for browsing."""
    uri, name = spotify_uri(query), words(query)
    exact, partial = [], []
    for track in tracks:
        title, artist = words(track["title"]), words(track.get("artist", ""))
        qualified = {
            phrase for a in (artist, *(words(a) for a in track.get("artist", "").split(",") if a))
            for phrase in (f"{title} by {a}", f"{title} af {a}", f"{a} {title}", f"{title} {a}")
        }
        if (uri and uri == track["uri"]) or (not uri and name and (name == title or name in qualified)):
            exact.append(track)
        elif not uri and all(word in f"{title} {artist}".split() for word in name.split()):
            partial.append(track)
    matches = exact or partial
    if not matches:
        return "no_match", []
    if action == "search":
        return "matches", matches[:DISPLAY_LIMIT]
    if len(exact) == 1:
        return "ready", exact
    return "ambiguous", matches[:DISPLAY_LIMIT]


class SongRadio:
    """HA's Spotify account is authoritative for membership and addition order."""

    def __init__(self, call, entry_id):
        self.call = call
        self.entry_id = entry_id

    def search_ma(self, name, person, limit):
        data = self.call("music_assistant/search", config_entry_id=self.entry_id, name=name,
                         media_type=["track"], limit=limit, username=person.lower())
        return data["tracks"]

    def metadata(self, track, person):
        # A share URL fetches this exact recording, even when Music Assistant returns a library URI.
        url = "https://open.spotify.com/track/" + track["uri"].split(":")[-1]
        rows = self.search_ma(url, person, 1)
        if rows:
            track = dict(track, title=rows[0]["name"], artist=", ".join(a["name"] for a in rows[0]["artists"]))
        return track

    def resolve(self, action, query, use_liked, person, account):
        if action not in ("play", "search") or (not query and not use_liked):
            return {"status": "no_match", "tracks": []}
        if use_liked:
            response = self.call("media_player/browse_media", entity_id=account,
                                 media_content_type="current_user_saved_tracks",
                                 media_content_id="current_user_saved_tracks")
            rows = response[account]["children"]
            tracks = [{"title": r["title"], "artist": "", "uri": spotify_uri(r["media_content_id"])}
                      for r in rows if spotify_uri(r.get("media_content_id"))]
            status, found = select_tracks(tracks, query, action)
            if not found and not spotify_uri(query):
                # The Spotify browser supplies titles and IDs, but no artists. Resolve
                # plausible same-title records before applying an artist qualifier.
                candidates = [t for t in tracks if f" {words(t['title'])} " in f" {words(query)} "]
                enriched = [self.metadata(t, person) for t in candidates[:DISPLAY_LIMIT]]
                status, found = select_tracks(enriched, query, action)
            if not found:
                found = tracks[:DISPLAY_LIMIT]
            found = [self.metadata(t, person) if not t["artist"] else t for t in found]
            return {"status": status, "tracks": found, "source": "recent_liked",
                    "checked": len(rows), "window": RECENT_LIMIT}

        uri = spotify_uri(query)
        if uri:
            track = self.metadata({"title": "", "artist": "", "uri": uri}, person)
            if not track["title"]:
                return {"status": "no_match", "tracks": []}
            return {"status": "ready" if action == "play" else "matches", "tracks": [track]}

        results = self.search_ma(query, person, 10)
        if not any(spotify_uri(row["uri"]) for row in results):
            # A matching library copy can short-circuit provider search. Spotify's
            # track filter also lets the catalogue supply unlinked recordings.
            results = self.search_ma(f"track:{query}", person, 10)
        tracks = []
        seen = set()
        for row in results:
            uri = spotify_uri(row["uri"])
            artist = ", ".join(a["name"] for a in row["artists"])
            key = (words(row["name"]), words(row.get("version") or ""), words(artist))
            if uri and key not in seen:
                title = row["name"] + (f" ({row['version']})" if row.get("version") else "")
                tracks.append({"title": title, "artist": artist, "uri": uri})
                seen.add(key)
        status, found = select_tracks(tracks, query, action)
        if not found and tracks:
            return {"status": "ambiguous" if action == "play" else "matches", "tracks": tracks[:DISPLAY_LIMIT]}
        return {"status": status, "tracks": found}
