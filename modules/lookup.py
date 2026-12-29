"""Shared lookups by ID or title, with one shape for every failure.

Each find_* function returns (result, None), or (None, response) where response is
the JSON a tool should return as is.
"""

import json

from plexapi.exceptions import NotFound  # type: ignore

MAX_MATCHES = 25


def failure(message, **extra):
    return json.dumps({"status": "error", "message": message, **extra}, indent=4)


def describe(item):
    """Identify an item well enough to tell it apart from others with the same title."""
    result = {"id": item.ratingKey, "title": item.title, "type": item.type}
    fields = {
        "season": {"show": "parentTitle", "season_number": "index"},
        "episode": {"show": "grandparentTitle", "season": "parentIndex", "episode": "index"},
        "album": {"artist": "parentTitle", "year": "year"},
        "track": {"artist": "grandparentTitle", "album": "parentTitle"},
        "playlist": {"playlist_type": "playlistType", "item_count": "leafCount"},
        "collection": {"item_count": "childCount"},
    }.get(item.type, {"year": "year"})
    for name, attribute in {**fields, "library": "librarySectionTitle"}.items():
        value = getattr(item, attribute, None)
        if value is not None:
            result[name] = value
    return result


def multiple_matches(items, message):
    return json.dumps({"status": "multiple_matches", "message": message, "count": len(items),
                       "matches": [describe(item) for item in items[:MAX_MATCHES]]}, indent=4)


def _same(left, right):
    return (left or "").strip().casefold() == (right or "").strip().casefold()


def find_section(plex, library_name):
    try:
        return plex.library.section(library_name), None
    except NotFound:
        available = ", ".join(section.title for section in plex.library.sections())
        return None, failure(f"Library '{library_name}' not found. Available libraries: {available}")


def find_media(plex, media_id=None, title=None, library_name=None, exact=False):
    """Find one media item. Tools that change it pass exact=True.

    Plex search is fuzzy, so with exact a lone result must also have the requested title.
    """
    if media_id is None and not title:
        return None, failure("Either a media ID or a title must be provided")
    if media_id is not None:
        try:
            item = plex.fetchItem(media_id)
        except NotFound:
            return None, failure(f"Media with ID '{media_id}' not found")
        if item.type in ("collection", "playlist"):
            return None, failure(f"ID '{media_id}' is a {item.type}, not a media item")
        return item, None

    if library_name:
        section, problem = find_section(plex, library_name)
        if problem:
            return None, problem
        results = section.hubSearch(title)
    else:
        results = plex.search(title)
    # The search also returns collections, and tags such as actors that have no rating key.
    results = [item for item in results if getattr(item, "ratingKey", None) is not None
               and item.type not in ("collection", "playlist")]
    if not results:
        return None, failure(f"No media found matching '{title}'")
    if len(results) > 1:
        return None, multiple_matches(results, f"Several items match '{title}'. Use the ID of the right one.")
    if exact and not _same(results[0].title, title):
        return None, failure(f"No exact match for '{title}'. Nothing was changed. "
                             "To use the item below, pass its ID.", matches=[describe(results[0])])
    return results[0], None


def _pick_by_title(candidates, title, kind):
    matches = [item for item in candidates if _same(item.title, title)]
    if not matches:
        return None, failure(f"No {kind} found with title '{title}'")
    if len(matches) > 1:
        return None, multiple_matches(matches, f"Several {kind}s are named '{title}'. Use {kind}_id.")
    return matches[0], None


def find_playlist(plex, playlist_id=None, title=None):
    if playlist_id is None and not title:
        return None, failure("Either playlist_id or playlist_title must be provided")
    playlists = plex.playlists()
    if playlist_id is None:
        return _pick_by_title(playlists, title, "playlist")
    # Resolve only among the selected user's playlists, never arbitrary media IDs.
    for playlist in playlists:
        if str(playlist.ratingKey) == str(playlist_id):
            return playlist, None
    return None, failure(f"Playlist with ID '{playlist_id}' not found")


def find_collection(plex, collection_id=None, title=None, library_name=None):
    if collection_id is None and not title:
        return None, failure("Either collection_id or collection_title must be provided")
    if collection_id is not None:
        try:
            item = plex.fetchItem(collection_id)
        except NotFound:
            return None, failure(f"Collection with ID '{collection_id}' not found")
        # Rating keys are shared by all items: treating a movie as a collection could
        # delete its media files.
        if item.type != "collection":
            return None, failure(f"ID '{collection_id}' is a {item.type}, not a collection. Nothing was changed.")
        return item, None
    if not library_name:
        return None, failure("library_name is required with collection_title")
    section, problem = find_section(plex, library_name)
    if problem:
        return None, problem
    return _pick_by_title(section.collections(), title, "collection")


def find_items(plex, sections, item_ids=None, item_titles=None):
    """Resolve items to add. Returns (items, details of what could not be resolved)."""
    items, not_found, possible = [], [], []
    for item_id in item_ids or []:
        try:
            items.append(plex.fetchItem(item_id))
        except NotFound:
            not_found.append(str(item_id))
    for title in item_titles or []:
        results = [item for section in sections for item in section.search(title=title)]
        exact = [item for item in results if _same(item.title, title)]
        if len(exact) == 1:
            items.append(exact[0])
        else:
            not_found.append(title)
            possible.extend(describe(item) for item in (exact or results)[:MAX_MATCHES])
    unresolved = {}
    if not_found:
        unresolved["items_not_found"] = not_found
    if possible:
        unresolved["possible_matches"] = possible
    return items, unresolved


def pick_members(items, item_ids=None, item_titles=None):
    """Choose which members of a collection or playlist to remove.

    Returns (chosen, what was not found, None), or (None, None, response) when a title
    fits several different members.
    """
    members = {}
    for item in items:  # A playlist can hold the same item several times
        members.setdefault(str(item.ratingKey), item)
    chosen, missing = {}, []
    for item_id in item_ids or []:
        if str(item_id) in members:
            chosen[str(item_id)] = members[str(item_id)]
        else:
            missing.append(str(item_id))
    for title in item_titles or []:
        found = [key for key, item in members.items() if _same(item.title, title)]
        if len(found) > 1:
            return None, None, multiple_matches(
                [members[key] for key in found],
                f"Several items are named '{title}'. Nothing was removed. Use item_ids.")
        if found:
            chosen[found[0]] = members[found[0]]
        else:
            missing.append(title)
    return list(chosen.values()), missing, None
