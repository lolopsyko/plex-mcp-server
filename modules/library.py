import json
import aiohttp
import asyncio
from collections import Counter, defaultdict
from datetime import datetime
from plexapi.exceptions import NotFound # type: ignore
from modules import mcp, connect_to_plex, READ_ONLY, WRITE
from modules.lookup import find_section
from modules.profiles import server_for_user
from urllib.parse import urlencode, urljoin
from typing import Optional, Union

def get_plex_headers(plex):
    """Get standard Plex headers for HTTP requests"""
    return {
        'X-Plex-Token': plex._token,
        'Accept': 'application/json'
    }

async def async_get_json(session, url, headers):
    """Helper function to make async HTTP requests"""
    async with session.get(url, headers=headers) as response:
        if response.status != 200:
            status = response.status
            try:
                error_body = await response.text()
                error_msg = error_body[:200]
            except Exception:
                error_msg = "Could not read error body"
            raise Exception(f"Plex API error {status}: {error_msg}")
        return await response.json()

PAGE_SIZE = 1000  # items per request when reading a whole library
MAX_REQUESTS = 6  # simultaneous requests to Plex from one tool call


async def _count(session, url, headers):
    """Number of items behind a URL, without downloading them."""
    headers = {**headers, 'X-Plex-Container-Start': '0', 'X-Plex-Container-Size': '0'}
    container = (await async_get_json(session, url, headers))['MediaContainer']
    return container.get('totalSize', container.get('size', 0))


async def _all_items(session, url, headers):
    """Every item behind a URL, read page by page."""
    items = []
    while True:
        page_headers = {**headers, 'X-Plex-Container-Start': str(len(items)),
                        'X-Plex-Container-Size': str(PAGE_SIZE)}
        container = (await async_get_json(session, url, page_headers))['MediaContainer']
        page = container.get('Metadata', [])
        items.extend(page)
        if not page or len(items) >= container.get('totalSize', len(items)):
            return items


async def _get_each(session, urls, headers):
    """Fetch several URLs at once, a few at a time, and return the answers in order."""
    semaphore = asyncio.Semaphore(MAX_REQUESTS)

    async def get(url):
        async with semaphore:
            return await async_get_json(session, url, headers)
    return await asyncio.gather(*(get(url) for url in urls))


def _tag_counts(items, field):
    return Counter(tag['tag'] for item in items for tag in item.get(field, []))


def _common_stats(items):
    """Top genres and studios, and items per decade. Empty ones are left out."""
    stats = {
        "topGenres": dict(_tag_counts(items, 'Genre').most_common(5)),
        "topStudios": dict(Counter(i['studio'] for i in items if i.get('studio')).most_common(5)),
        "byDecade": dict(sorted(Counter(i['year'] // 10 * 10 for i in items if i.get('year')).items())),
    }
    return {name: values for name, values in stats.items() if values}


def _music_stats(artists, tracks):
    tracks_by_artist = defaultdict(list)
    for track in tracks:
        tracks_by_artist[str(track.get('grandparentRatingKey'))].append(track)
    
    total_tracks = total_albums = 0
    genres, years, formats = Counter(), Counter(), Counter()
    artist_plays, album_plays = Counter(), Counter()
    for artist in artists:
        name = artist.get('title', '')
        artist_tracks = tracks_by_artist.get(str(artist.get('ratingKey')), [])
        total_tracks += len(artist_tracks)
        total_albums += len({t['parentTitle'] for t in artist_tracks if t.get('parentTitle')})
        genres.update(_tag_counts(artist_tracks, 'Genre'))
        for track in artist_tracks:
            plays = track.get('viewCount', 0)
            artist_plays[name] += plays
            if track.get('parentTitle'):
                album_plays[f"{name} - {track['parentTitle']}"] += plays
            year = track.get('parentYear') or track.get('year')
            if year:
                years[year] += 1
            media = (track.get('Media') or [{}])[0]
            if 'audioCodec' in media:
                formats[media['audioCodec']] += 1
    
    details = {
        "topGenres": dict(genres.most_common(10)),
        "topArtists": dict(artist_plays.most_common(10)),
        "topAlbums": dict(album_plays.most_common(10)),
        "byYear": dict(sorted(years.items())),
        "audioFormats": dict(formats),
    }
    return {"count": len(artists), "totalTracks": total_tracks, "totalAlbums": total_albums,
            "totalPlays": sum(artist_plays.values()),
            **{name: values for name, values in details.items() if values}}


@mcp.tool(annotations=READ_ONLY)
def library_list() -> str:
    """List all available libraries on the Plex server."""
    try:
        plex = connect_to_plex()
        libraries = plex.library.sections()
        
        if not libraries:
            return json.dumps({"message": "No libraries found on your Plex server."})
        
        libraries_dict = {}
        for lib in libraries:
            libraries_dict[lib.title] = {
                "type": lib.type,
                "libraryId": lib.key,
                "totalSize": lib.totalSize,
                "uuid": lib.uuid,
                "locations": lib.locations,
                "updatedAt": lib.updatedAt.isoformat() if lib.updatedAt else None
            }
        
        return json.dumps(libraries_dict)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error listing libraries: {str(e)}"})

@mcp.tool(annotations=READ_ONLY)
async def library_get_stats(library_name: str) -> str:
    """Get statistics for a specific library.
    
    Args:
        library_name: Name of the library to get stats for
    """
    try:
        plex = await asyncio.to_thread(connect_to_plex)
        base_url = plex._baseurl
        headers = get_plex_headers(plex)
        
        async with aiohttp.ClientSession() as session:
            # First get library sections
            sections_url = urljoin(base_url, 'library/sections')
            sections_data = await async_get_json(session, sections_url, headers)
            
            target_section = None
            for section in sections_data['MediaContainer']['Directory']:
                if section['title'].lower() == library_name.lower():
                    target_section = section
                    break
                    
            if not target_section:
                return json.dumps({"status": "error", "message": f"Library '{library_name}' not found"})
                
            section_id = target_section['key']
            library_type = target_section['type']
            
            # Create base result
            result = {
                "name": target_section['title'],
                "type": library_type,
                "totalItems": 0  # The section list has no count: set from the items below
            }
            
            all_url = urljoin(base_url, f'library/sections/{section_id}/all')
            if library_type == 'movie':
                movies, unwatched = await asyncio.gather(
                    _all_items(session, all_url, headers),
                    _count(session, f'{all_url}?unwatched=1', headers))
                result["totalItems"] = len(movies)
                result["movieStats"] = {"count": len(movies), "unwatched": unwatched, **_common_stats(movies)}
                directors = dict(_tag_counts(movies, 'Director').most_common(5))
                if directors:
                    result["movieStats"]["topDirectors"] = directors
            
            elif library_type == 'show':
                shows, unwatched, seasons, episodes = await asyncio.gather(
                    _all_items(session, all_url, headers),
                    _count(session, f'{all_url}?unwatched=1', headers),
                    _count(session, f'{all_url}?type=3', headers),
                    _count(session, f'{all_url}?type=4', headers))
                result["totalItems"] = len(shows)
                result["showStats"] = {"shows": len(shows), "seasons": seasons, "episodes": episodes,
                                       "unwatchedShows": unwatched, **_common_stats(shows)}
            
            elif library_type == 'artist':
                artists, tracks = await asyncio.gather(
                    _all_items(session, all_url, headers),
                    _all_items(session, f'{all_url}?type=10', headers))
                result["totalItems"] = len(artists)
                result["musicStats"] = _music_stats(artists, tracks)
            
            else:
                result["totalItems"] = await _count(session, all_url, headers)
            
            return json.dumps(result)
            
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error getting library stats: {str(e)}"})

@mcp.tool(annotations=WRITE)
def library_refresh(library_name: Optional[str] = None) -> str:
    """Refresh a specific library or all libraries.
    
    Args:
        library_name: Optional name of the library to refresh (refreshes all if None)
    """
    try:
        plex = connect_to_plex()
        
        if library_name:
            # Refresh a specific library
            section, problem = find_section(plex, library_name)
            if problem:
                return problem
            
            # Refresh the library
            section.refresh()
            return json.dumps({"success": True, "message": f"Refreshing library '{section.title}'. This may take some time."})
        else:
            # Refresh all libraries
            plex.library.refresh()
            return json.dumps({"success": True, "message": "Refreshing all libraries. This may take some time."})
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error refreshing library: {str(e)}"})

@mcp.tool(annotations=WRITE)
def library_scan(library_name: str, path: Optional[str] = None) -> str:
    """Scan a specific library or part of a library.
    
    Args:
        library_name: Name of the library to scan
        path: Optional specific path to scan within the library
    """
    try:
        plex = connect_to_plex()
        
        section, problem = find_section(plex, library_name)
        if problem:
            return problem
        
        # Scan the library
        if path:
            try:
                section.update(path=path)
                return json.dumps({"success": True, "message": f"Scanning path '{path}' in library '{section.title}'. This may take some time."})
            except NotFound:
                return json.dumps({"status": "error", "message": f"Path '{path}' not found in library '{section.title}'."})
        else:
            section.update()
            return json.dumps({"success": True, "message": f"Scanning library '{section.title}'. This may take some time."})
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error scanning library: {str(e)}"})

@mcp.tool(annotations=READ_ONLY)
def library_get_details(library_name: str) -> str:
    """Get detailed information about a specific library, including folder paths and settings.
    
    Args:
        library_name: Name of the library to get details for
    """
    try:
        plex = connect_to_plex()
        
        target_section, problem = find_section(plex, library_name)
        if problem:
            return problem
        
        # Create the result dictionary
        result = {
            "name": target_section.title,
            "type": target_section.type,
            "uuid": target_section.uuid,
            "totalItems": target_section.totalSize,
            "locations": target_section.locations,
            "agent": target_section.agent,
            "scanner": target_section.scanner,
            "language": target_section.language
        }
        
        return json.dumps(result)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error getting library details: {str(e)}"})

# Fields reported for each type: name in the result, attribute, value when missing
RECENT_FIELDS = {
    'movie': [("title", 'title', 'Unknown'), ("year", 'year', '')],
    'show': [("title", 'title', 'Unknown'), ("year", 'year', '')],
    'season': [("showTitle", 'parentTitle', 'Unknown Show'), ("seasonNumber", 'index', '?')],
    'episode': [("showTitle", 'grandparentTitle', 'Unknown Show'), ("seasonNumber", 'parentIndex', '?'),
                ("episodeNumber", 'index', '?'), ("title", 'title', 'Unknown')],
    'album': [("artist", 'parentTitle', 'Unknown Artist'), ("title", 'title', 'Unknown')],
    'track': [("artist", 'grandparentTitle', 'Unknown Artist'), ("album", 'parentTitle', 'Unknown Album'),
              ("title", 'title', 'Unknown')],
}


@mcp.tool(annotations=READ_ONLY)
def library_get_recently_added(count: int = 50, library_name: Optional[str] = None) -> str:
    """Get recently added media across all libraries or in a specific library.
    
    Args:
        count: Number of items to return (default: 50)
        library_name: Optional library name to limit results to
    """
    try:
        plex = connect_to_plex()
        
        # Check if we need to filter by library
        if library_name:
            section, problem = find_section(plex, library_name)
            if problem:
                return problem
            
            # Get recently added from this library
            recent = section.recentlyAdded(maxresults=count)
        else:
            # Get recently added across all libraries
            recent = plex.library.recentlyAdded()
            # Sort by date added (newest first) and limit to count
            recent = sorted(recent, key=lambda x: getattr(x, 'addedAt', None) or datetime.min, reverse=True)[:count]
        
        if not recent:
            return json.dumps({"message": "No recently added items found."})
        
        # Prepare the result
        result = {
            "count": len(recent),
            "requestedCount": count,
            "library": library_name if library_name else "All Libraries",
            "items": {}
        }
        
        # Group results by type
        for item in recent:
            item_type = getattr(item, 'type', 'unknown')
            fields = RECENT_FIELDS.get(item_type, [("title", 'title', 'Unknown')])
            result["items"].setdefault(item_type, []).append({
                **{name: getattr(item, attribute, default) for name, attribute, default in fields},
                "addedAt": str(getattr(item, 'addedAt', 'Unknown date'))
            })
        
        return json.dumps(result)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error getting recently added items: {str(e)}"})

@mcp.tool(annotations=READ_ONLY)
async def library_get_contents(
    library_name: Optional[str] = None,
    unwatched: bool = False, 
    watched: bool = False,
    sort: Optional[str] = None, 
    offset: int = 0, 
    limit: int = 50,
    genre: Optional[str] = None,
    year: Optional[Union[int, str]] = None,
    content_rating: Optional[str] = None,
    director: Optional[str] = None,
    actor: Optional[str] = None,
    writer: Optional[str] = None,
    resolution: Optional[str] = None,
    network: Optional[str] = None,
    studio: Optional[str] = None,
    username: Optional[str] = None,
    title: Optional[str] = None,
    media_type: Optional[str] = None
) -> str:
    """Get filtered, paginated items from one library or across accessible libraries.
    
    Args:
        library_name: Optional library name. Omit to search all accessible libraries; media_type is then required.
        media_type: movie, show, episode, artist, album, or track. Defaults to the named library type.
        unwatched: Only unplayed items; for shows, those with unwatched episodes (including partial shows).
        watched: Only return played items; for shows, those with no unwatched episodes.
            Partially watched shows are excluded; inspect watchStatus and watchedEpisodeCount.
            Cannot be combined with unwatched. Watch state belongs to the selected user.
        sort: Sort order (e.g., 'addedAt:desc', 'title:asc')
        offset: Number of items to skip (default: 0)
        limit: Maximum number of items to return (default: 50)
        title: Case-insensitive Plex title search, not exact-only or arbitrary substring matching.
            Searches names of the selected media_type; TV libraries default to show names.
            Applied before pagination and combined with the other filters.
        genre: Filter by genre tag (parent show genre for episodes).
        year: Filter by release year (parent album year for tracks).
        content_rating: Filter by content rating (e.g., 'PG-13')
        director: Filter by director tag
        actor: Filter by actor tag
        writer: Filter by writer tag
        resolution: Filter by resolution (e.g., '4k', '1080')
        network: Filter by network tag (primarily for TV)
        studio: Filter by studio (parent show for episodes, parent album for tracks).
        username: Optional Plex username or profile title; omit for the configured account. Failed access returns an error.
    
    Returns:
        JSON string listing items with media_id and pagination metadata. For shows,
        watched means all available episodes are played; watchStatus distinguishes
        unwatched, partial, and watched. Empty shows are unwatched.
        Movies also include inProgress (a positive saved playback offset) and
        progressPercent (0-100, or null if duration is unknown), independently of
        watched and Continue Watching membership. This is not live playback status.
    """
    type_ids = {"movie": 1, "show": 2, "episode": 4, "artist": 8, "album": 9, "track": 10}
    if media_type is not None and media_type not in type_ids:
        return json.dumps({"status": "error", "message": "media_type must be movie, show, episode, artist, album, or track"})
    if not library_name and not media_type:
        return json.dumps({"status": "error", "message": "Specify library_name or media_type"})
    if resolution is not None:
        resolution = resolution.strip().lower()
        if resolution not in {'sd', '480', '576', '720', '1080', '2k', '4k', '8k'}:
            return json.dumps({"status": "error", "message": 'resolution must be sd, 480, 576, 720, 1080, 2k, 4k, or 8k'})
    if offset < 0 or limit < 1:
        return json.dumps({"status": "error", "message": "offset must be nonnegative and limit must be positive"})
    if watched and unwatched:
        return json.dumps({"status": "error", "message": "watched and unwatched cannot both be true"})

    try:
        plex = await asyncio.to_thread(lambda: server_for_user(connect_to_plex(), username=username))
        base_url = plex._baseurl
        headers = get_plex_headers(plex)
        
        async with aiohttp.ClientSession() as session:
            section_id = None
            target_section = {"title": "All libraries", "type": media_type}
            if library_name:
                sections_data = await async_get_json(session, urljoin(base_url, 'library/sections'), headers)
                target_section = next((section for section in sections_data['MediaContainer']['Directory']
                                       if section['title'].lower() == library_name.lower()), None)
                if target_section is None:
                    return json.dumps({"status": "error", "message": f"Library '{library_name}' not found."})
                section_id = target_section['key']
                allowed = {'movie': {'movie'}, 'show': {'show', 'episode'},
                           'artist': {'artist', 'album', 'track'}}
                if media_type and media_type not in allowed.get(target_section['type'], set()):
                    return json.dumps({"status": "error", "message": f"media_type '{media_type}' is incompatible with this library"})
            library_type = media_type or target_section['type']

            # Build query parameters for filtering and pagination
            # Plex supports 'start' and 'size' as query parameters for library sections
            query_params = {
                'start': offset,
                'size': limit
            }
            if media_type:
                query_params['type'] = type_ids[media_type]
            watch_filter = 'show.unwatchedLeaves' if library_type == 'show' else 'unwatched'
            if unwatched:
                query_params[watch_filter] = '1'
            elif watched:
                query_params[watch_filter] = '0'
            if sort:
                query_params['sort'] = sort
            
            # Add advanced filters
            if title and title.strip():
                query_params['title'] = title.strip()
            if genre:
                query_params['genre'] = genre
            if year is not None:
                query_params['year'] = str(year)
            if content_rating:
                query_params['contentRating'] = content_rating
            if director:
                query_params['director'] = director
            if actor:
                query_params['actor'] = actor
            if writer:
                query_params['writer'] = writer
            if resolution:
                query_params['resolution'] = resolution
            if network:
                query_params['network'] = network
            if studio:
                query_params['studio'] = studio
            
            # Qualify parent metadata filters, and reject combinations Plex would ignore.
            supplied = {k: v for k, v in {
                'genre': genre, 'year': year, 'contentRating': content_rating,
                'director': director, 'actor': actor, 'writer': writer,
                'resolution': resolution, 'network': network, 'studio': studio,
            }.items() if v is not None and v != ''}
            supported = {
                'movie': {'genre', 'year', 'contentRating', 'director', 'actor', 'writer', 'resolution', 'studio'},
                'show': {'genre', 'year', 'contentRating', 'director', 'actor', 'writer', 'network', 'studio'},
                'episode': {'genre', 'year', 'contentRating', 'director', 'actor', 'writer', 'resolution', 'network', 'studio'},
                'artist': {'genre'}, 'album': {'genre', 'year', 'studio'},
                'track': {'genre', 'year', 'studio'},
            }
            invalid = set(supplied) - supported.get(library_type, set())
            if invalid:
                return json.dumps({"status": "error", "message": f"Unsupported filters for {library_type}: {', '.join(sorted(invalid))}"})
            for field in list(supplied):
                if library_type == 'episode' and field in {'genre', 'contentRating', 'director', 'actor', 'writer', 'network', 'studio'}:
                    query_params['show.' + field] = query_params.pop(field)
                elif library_type == 'track' and field in {'year', 'studio'}:
                    query_params['album.' + field] = query_params.pop(field)

            # Also set pagination headers which Plex often expects/supports
            request_headers = headers.copy()
            request_headers['X-Plex-Container-Start'] = str(offset)
            request_headers['X-Plex-Container-Size'] = str(limit)
            
            # Get items with filters and pagination
            endpoint = f'library/sections/{section_id}/all' if section_id else 'library/all'
            all_items_url = urljoin(base_url, f'{endpoint}?{urlencode(query_params)}')
            all_data = await async_get_json(session, all_items_url, request_headers)
            all_data = all_data['MediaContainer']
            
            # Prepare the result
            result = {
                "name": target_section['title'],
                "type": library_type,
                "totalItems": all_data.get('totalSize', all_data.get('size', 0)),
                "offset": offset,
                "limit": limit,
                "size": all_data.get('size', 0),
                "items": []
            }
            
            # Process items based on library type
            if library_type in ('movie', 'episode', 'track'):
                for item in all_data.get('Metadata', []):
                    year = item.get('year', 'Unknown')
                    duration = item.get('duration') or 0
                    # Convert duration from milliseconds to hours and minutes
                    hours, remainder = divmod(duration // 1000, 3600)
                    minutes, seconds = divmod(remainder, 60)
                    
                    # Get media info
                    media_info = {}
                    if 'Media' in item:
                        media = item['Media'][0] if item['Media'] else {}
                        resolution = media.get('videoResolution', '')
                        codec = media.get('videoCodec', '')
                        if resolution and codec:
                            media_info = {
                                "resolution": resolution,
                                "codec": codec
                            }
                    
                    # Check if watched
                    watched = item.get('viewCount', 0) > 0
                    # Saved progress is independent of completed plays and may
                    # remain even when Plex omits the movie from Continue Watching.
                    playback_offset = max(0, item.get('viewOffset') or 0)
                    progress_percent = (
                        round(min(100, playback_offset / duration * 100), 1)
                        if duration > 0 else None
                    )
                    
                    result["items"].append({
                        "media_id": item.get('ratingKey'),
                        "title": item.get('title', ''),
                        "year": year,
                        "duration": {
                            "hours": hours,
                            "minutes": minutes
                        },
                        "mediaInfo": media_info,
                        "watched": watched,
                        "inProgress": playback_offset > 0,
                        "progressPercent": progress_percent
                    })
            
            elif library_type == 'show':
                # The listing normally has the episode counts. Ask for a show only without them.
                shows = all_data.get('Metadata', [])
                counts = ('childCount', 'leafCount', 'viewedLeafCount')
                incomplete = [show for show in shows if any(show.get(name) is None for name in counts)]
                responses = await _get_each(
                    session, [urljoin(base_url, f'library/metadata/{show["ratingKey"]}') for show in incomplete], headers)
                details = {show["ratingKey"]: response['MediaContainer']['Metadata'][0]
                           for show, response in zip(incomplete, responses)}
                
                for item in shows:
                    show_data = details.get(item["ratingKey"], item)
                    
                    year = item.get('year', 'Unknown')
                    season_count = show_data.get('childCount', 0)
                    episode_count = show_data.get('leafCount', 0)
                    watched_episode_count = show_data.get('viewedLeafCount', 0)
                    fully_watched = episode_count > 0 and watched_episode_count >= episode_count
                    watch_status = "watched" if fully_watched else (
                        "partial" if watched_episode_count > 0 else "unwatched"
                    )
                    
                    result["items"].append({
                        "media_id": item.get('ratingKey'),
                        "title": item.get('title', ''),
                        "year": year,
                        "seasonCount": season_count,
                        "episodeCount": episode_count,
                        "watchedEpisodeCount": watched_episode_count,
                        "watchStatus": watch_status,
                        "watched": fully_watched
                    })
            
            elif library_type == 'artist':
                # Track-level data gives more accurate counts than the artist rows
                artists = [artist for artist in all_data.get('Metadata', []) if artist.get('ratingKey')]
                responses = await _get_each(
                    session, [urljoin(base_url, f'{endpoint}?artist.id={artist["ratingKey"]}&type=10')
                              for artist in artists], headers)
                
                for artist, response in zip(artists, responses):
                    tracks = response.get('MediaContainer', {}).get('Metadata', [])
                    result["items"].append({
                        "media_id": artist['ratingKey'],
                        "title": artist.get('title', ''),
                        "albumCount": len({t['parentTitle'] for t in tracks if t.get('parentTitle')}),
                        "trackCount": len(tracks),
                        # Fall back to the artist's own counts when no track has any
                        "viewCount": sum(t.get('viewCount', 0) for t in tracks) or artist.get('viewCount', 0),
                        "skipCount": sum(t.get('skipCount', 0) for t in tracks) or artist.get('skipCount', 0)
                    })
            
            else:
                # Generic handler for other types
                for item in all_data.get('Metadata', []):
                    result["items"].append({
                        "media_id": item.get('ratingKey'),
                        "title": item.get('title', '')
                    })
            
            # Preserve existing fields while identifying the originating library and parent media.
            for formatted, raw in zip(result['items'], all_data.get('Metadata', [])):
                if media_type or not library_name:
                    formatted['type'] = raw.get('type', library_type)
                    formatted['library'] = raw.get('librarySectionTitle', library_name)
                    formatted['library_id'] = raw.get('librarySectionID', section_id)
                    if library_type == 'episode':
                        formatted.update(show=raw.get('grandparentTitle'), season=raw.get('parentIndex'),
                                         episode=raw.get('index'))
                    elif library_type == 'track':
                        formatted.update(artist=raw.get('grandparentTitle'), album=raw.get('parentTitle'))
                    elif library_type == 'artist':
                        formatted['watched'] = formatted['viewCount'] > 0
                    elif library_type == 'album':
                        formatted.update(artist=raw.get('parentTitle'), viewCount=raw.get('viewCount', 0) or 0,
                                         watched=(raw.get('viewCount', 0) or 0) > 0)

            return json.dumps(result)
            
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error getting library contents: {str(e)}"})
