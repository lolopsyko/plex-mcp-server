from modules import mcp, connect_to_plex, DESTRUCTIVE, READ_ONLY, WRITE
from modules.profiles import server_for_user
from modules import safety
from modules.lookup import failure, find_media
import asyncio
from typing import List
from plexapi.exceptions import NotFound # type: ignore
import os
import json

@mcp.tool(annotations=READ_ONLY)
def media_search(query: str, content_type: str = None) -> str:
    """Search for media across all libraries.
    
    Args:
        query: Search term to look for
        content_type: Optional content type to limit search to (movie, show, episode, track, album, artist or use comma-separated values for HTTP API like movies,music,tv)
    """
    try:
        import requests
        from urllib.parse import urlencode

        # Get Plex URL and token from environment
        plex_url = os.environ.get("PLEX_URL", "").rstrip('/')
        plex_token = os.environ.get("PLEX_TOKEN", "")
        
        if not plex_url or not plex_token:
            return json.dumps({
                "status": "error",
                "message": "PLEX_URL or PLEX_TOKEN environment variables not set"
            })
        
        # Prepare the search query parameters
        params = {
            "query": query,
            "limit": 100,  # Ensure we get a good number of results
            "includeCollections": 1,
            "includeExternalMedia": 1
        }
        
        # Add content type filter depending on the value provided
        if content_type:
            # Map content_type to searchTypes parameter if needed
            content_type_map = {
                "movie": "movies",
                "show": "tv",
                "episode": "tv",
                "track": "music",
                "album": "music",
                "artist": "music"
            }
            
            # If it contains a comma, it's already in searchTypes format
            if ',' in content_type:
                params["searchTypes"] = content_type
            elif content_type in content_type_map:
                # Use searchTypes for better results
                params["searchTypes"] = content_type_map[content_type]
                # Also add the specific type filter for more precise filtering
                params["type"] = content_type
            else:
                # Just use the provided type directly
                params["type"] = content_type
                
        # Add headers for JSON response
        headers = {
            'Accept': 'application/json',
            # In a header, so errors that quote the URL cannot reveal it
            'X-Plex-Token': plex_token
        }
        
        # Construct the URL
        search_url = f"{plex_url}/library/search?{urlencode(params)}"
        
        # Make the request
        response = requests.get(search_url, headers=headers, timeout=10)
        response.raise_for_status()
        data = response.json()
        
        # For consistency, return in the same format as before but using the direct HTTP response
        if 'MediaContainer' not in data or 'SearchResult' not in data.get('MediaContainer', {}):
            return json.dumps({
                "status": "success",
                "message": f"No results found for '{query}'.",
                "count": 0,
                "results": []
            })
        
        # Format and organize search results
        results_by_type = {}
        total_count = 0
        
        for search_result in data['MediaContainer']['SearchResult']:
            if 'Metadata' not in search_result:
                continue
                
            item = search_result['Metadata']
            item_type = item.get('type', 'unknown')
            
            # Apply additional filter only when content_type is specified and not comma-separated
            # This is to ensure we only return the exact type the user asked for
            if content_type and ',' not in content_type and content_type not in content_type_map:
                if item_type != content_type:
                    continue
            
            # When specific content_type is requested but internal mapping is used,
            # ensure we only return that specific type
            if content_type and content_type in content_type_map and ',' not in content_type:
                if content_type != item_type:
                    continue
            
            if item_type not in results_by_type:
                results_by_type[item_type] = []
            
            # Extract relevant information based on item type
            formatted_item = {
                "title": item.get('title', 'Unknown'),
                "type": item_type,
                "rating_key": item.get('ratingKey')
            }
            
            if item_type == 'movie':
                formatted_item["year"] = item.get('year')
                formatted_item["rating"] = item.get('rating')
                formatted_item["summary"] = item.get('summary')
                
            elif item_type == 'show':
                formatted_item["year"] = item.get('year')
                formatted_item["summary"] = item.get('summary')
                
            elif item_type == 'season':
                formatted_item["show_title"] = item.get('parentTitle', 'Unknown Show')
                formatted_item["season_number"] = item.get('index')
                
            elif item_type == 'episode':
                formatted_item["show_title"] = item.get('grandparentTitle', 'Unknown Show')
                formatted_item["season_number"] = item.get('parentIndex')
                formatted_item["episode_number"] = item.get('index')
                
            elif item_type == 'track':
                formatted_item["artist"] = item.get('grandparentTitle', 'Unknown Artist')
                formatted_item["album"] = item.get('parentTitle', 'Unknown Album')
                formatted_item["track_number"] = item.get('index')
                formatted_item["duration"] = item.get('duration')
                formatted_item["library"] = item.get('librarySectionTitle')
                
            elif item_type == 'album':
                formatted_item["artist"] = item.get('parentTitle', 'Unknown Artist')
                formatted_item["year"] = item.get('parentYear')
                formatted_item["library"] = item.get('librarySectionTitle')
                
            elif item_type == 'artist':
                formatted_item["art"] = item.get('art')
                formatted_item["thumb"] = item.get('thumb')
                formatted_item["library"] = item.get('librarySectionTitle')
            
            # Add any media info if available
            if 'Media' in item:
                media_info = item['Media'][0] if isinstance(item['Media'], list) and item['Media'] else item['Media']
                if isinstance(media_info, dict):
                    if item_type in ['movie', 'show', 'episode']:
                        formatted_item["resolution"] = media_info.get('videoResolution')
                        formatted_item["container"] = media_info.get('container')
                        formatted_item["codec"] = media_info.get('videoCodec')
                    elif item_type in ['track']:
                        formatted_item["audio_codec"] = media_info.get('audioCodec')
                        formatted_item["bitrate"] = media_info.get('bitrate')
                        formatted_item["container"] = media_info.get('container')
            
            # Add thumbnail/artwork info
            if item_type == 'track':
                if 'thumb' in item:
                    formatted_item["thumb"] = item.get('thumb')
                if 'parentThumb' in item:
                    formatted_item["album_thumb"] = item.get('parentThumb')
                if 'grandparentThumb' in item:
                    formatted_item["artist_thumb"] = item.get('grandparentThumb')
                if 'art' in item:
                    formatted_item["art"] = item.get('art')
            
            results_by_type[item_type].append(formatted_item)
            total_count += 1
        
        # For cleaner display, organize by type
        type_order = ['track', 'album', 'artist', 'movie', 'show', 'season', 'episode']
        ordered_results = {}
        for type_name in type_order:
            if type_name in results_by_type:
                ordered_results[type_name] = results_by_type[type_name]
        
        # Add any remaining types
        for type_name in results_by_type:
            if type_name not in ordered_results:
                ordered_results[type_name] = results_by_type[type_name]
        
        return json.dumps({
            "status": "success",
            "message": f"Found {total_count} results for '{query}'",
            "query": query,
            "content_type": content_type,
            "total_count": total_count,
            "results_by_type": ordered_results
        }, indent=2)
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error searching: {str(e)}"
        })

@mcp.tool(annotations=READ_ONLY)
async def media_get_details(media_title: str = None, media_id: int = None, library_name: str = None, username: str = None) -> str:
    """Get detailed information about a specific media item using PlexAPI's Media and Mixin functions.
    
    Args:
        media_title: Title of the media to get details for (optional if media_id is provided)
        media_id: Plex media ID/rating key to directly fetch the item (optional if media_title is provided)
        library_name: Optional library name to limit search to when using media_title
        username: Optional Plex username or profile title; omit for the configured account. Failed access returns an error.

    Movie, episode and track results include watched, view_count, playback_offset_ms,
    in_progress and progress_percent for the selected user. Saved progress is not live playback.
    Show, season, album and artist results include watched, watch_status (watched/partial/unwatched),
    watched_count and total_count.
    """
    try:
        def get_details():
            plex = server_for_user(connect_to_plex(), username=username)
            media, problem = find_media(plex, media_id, media_title, library_name)
            return problem or json.dumps(get_media_details(media), indent=4)
        # Entirely in the thread: reading an item's attributes can query Plex too
        return await asyncio.to_thread(get_details)
    
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error getting media details: {str(e)}"}, indent=4)

# Helper function to extract media details
def get_media_details(media):
    """Extract details from a media object and return as a dictionary."""
    # Format duration as HH:MM:SS
    def format_duration(ms):
        if not ms:
            return None
        # Convert milliseconds to seconds
        seconds = ms // 1000
        # Calculate hours, minutes, seconds
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        seconds = seconds % 60
        # Format as HH:MM:SS
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    
    details = {
        'title': getattr(media, 'title', 'Unknown'),
        'type': getattr(media, 'type', 'unknown'),
        'id': getattr(media, 'ratingKey', None),
        'added_at': getattr(media, 'addedAt', None).strftime("%Y-%m-%d %H:%M:%S") if hasattr(media, 'addedAt') and media.addedAt else None,
        'rating': getattr(media, 'rating', None),
        'content_rating': getattr(media, 'contentRating', None),
        'duration': format_duration(getattr(media, 'duration', None)) if hasattr(media, 'duration') and media.duration else None,
        'studio': getattr(media, 'studio', None),
        'year': getattr(media, 'year', None),
    }
    
    if media.type in ("movie", "episode", "track"):
        view_count = getattr(media, "viewCount", 0) or 0
        offset = max(0, getattr(media, "viewOffset", 0) or 0)
        duration = getattr(media, "duration", 0) or 0
        details.update({
            "view_count": view_count,
            "watched": view_count > 0,
            "playback_offset_ms": offset,
            "in_progress": offset > 0,
            "progress_percent": round(min(100, 100 * offset / duration), 1) if duration > 0 else None,
        })
    elif media.type in ("show", "season", "album", "artist"):
        details.update(_watch_state(media))

    # Add type-specific fields
    if media.type == 'movie':
        details['summary'] = getattr(media, 'summary', None) if hasattr(media, 'summary') else None
        details['rating'] = getattr(media, 'userRating', None) if hasattr(media, 'userRating') else getattr(media, 'rating', None)
    elif media.type == 'show':
        try:
            details['summary'] = getattr(media, 'summary', None) if hasattr(media, 'summary') else None
            
            # Fix rating display - check for userRating first, then regular rating
            user_rating = getattr(media, 'userRating', None)
            if user_rating is not None:
                details['rating'] = user_rating
            # Make sure to keep the content rating
            details['content_rating'] = getattr(media, 'contentRating', None)
            
            details['seasons_count'] = len(media.seasons()) if hasattr(media, 'seasons') and callable(media.seasons) else 0
            details['episodes_count'] = len(media.episodes()) if hasattr(media, 'episodes') and callable(media.episodes) else 0
            
            # Add list of seasons with episodes
            if hasattr(media, 'seasons') and callable(media.seasons):
                seasons = media.seasons()
                seasons_list = []
                
                for season in seasons:
                    season_data = {
                        'title': getattr(season, 'title', f"Season {getattr(season, 'index', 'Unknown')}"),
                        'id': getattr(season, 'ratingKey', None),
                        'season_number': getattr(season, 'index', None),
                        'episodes_count': 0,
                        'episodes': []
                    }
                    
                    # Add episodes for this season
                    if hasattr(season, 'episodes') and callable(season.episodes):
                        try:
                            episodes = season.episodes()
                            season_data['episodes_count'] = len(episodes)
                            
                            for episode in episodes:
                                episode_data = {
                                    'title': getattr(episode, 'title', 'Unknown'),
                                    'id': getattr(episode, 'ratingKey', None),
                                    'episode_number': getattr(episode, 'index', None),
                                    'duration': format_duration(getattr(episode, 'duration', None)) if hasattr(episode, 'duration') and episode.duration else None
                                }
                                season_data['episodes'].append(episode_data)
                        except Exception as e:
                            season_data['error'] = str(e)
                    
                    seasons_list.append(season_data)
                
                details['seasons'] = seasons_list
        except Exception as e:
            details['summary'] = None
            details['seasons_count'] = 0
            details['episodes_count'] = 0
            details['error_details'] = str(e)
    elif media.type == 'episode':
        details['show_title'] = getattr(media, 'grandparentTitle', None)
        details['season_number'] = getattr(media, 'parentIndex', None)
        details['episode_number'] = getattr(media, 'index', None)
        details['summary'] = getattr(media, 'summary', None) if hasattr(media, 'summary') else None
        details['rating'] = getattr(media, 'userRating', None) if hasattr(media, 'userRating') else getattr(media, 'rating', None)
        
        # Remove studio field for episodes
        if 'studio' in details:
            del details['studio']
    elif media.type == 'artist':
        try:   
            details['summary'] = getattr(media, 'summary', None) if hasattr(media, 'summary') else None
            details['albums_count'] = len(media.albums()) if hasattr(media, 'albums') and callable(media.albums) else 0
            details['tracks_count'] = len(media.tracks()) if hasattr(media, 'tracks') and callable(media.tracks) else 0
            details['rating'] = getattr(media, 'userRating', None) if hasattr(media, 'userRating') else getattr(media, 'rating', None)
            
            # Remove fields not needed for artists
            if 'content_rating' in details:
                del details['content_rating']
            if 'duration' in details:
                del details['duration']
            if 'studio' in details:
                del details['studio']
            if 'year' in details:
                del details['year']
            
            # Add list of albums
            if hasattr(media, 'albums') and callable(media.albums):
                albums = media.albums()
                albums_list = []
                for album in albums:
                    albums_list.append({
                        'title': getattr(album, 'title', 'Unknown'),
                        'id': getattr(album, 'ratingKey', None),
                        'year': getattr(album, 'year', None),
                        'tracks_count': len(album.tracks()) if hasattr(album, 'tracks') and callable(album.tracks) else 0
                    })
                details['albums'] = albums_list
        except Exception as e:
            details['summary'] = None
            details['albums_count'] = 0
            details['tracks_count'] = 0
            details['error_details'] = str(e)
    elif media.type == 'album':
        details['summary'] = getattr(media, 'summary', None) if hasattr(media, 'summary') else None
        details['artist'] = getattr(media, 'parentTitle', 'Unknown Artist')
        details['artist_id'] = getattr(media, 'parentRatingKey', None)
        details['rating'] = getattr(media, 'userRating', None) if hasattr(media, 'userRating') else getattr(media, 'rating', None)
        
        # Remove content_rating field for albums
        if 'content_rating' in details:
            del details['content_rating']
        
        try:
            # Calculate total duration of all tracks
            total_duration_ms = 0
            if hasattr(media, 'tracks') and callable(media.tracks):
                tracks = media.tracks()
                details['tracks_count'] = len(tracks)
                
                # Add list of tracks and calculate total duration
                tracks_list = []
                for track in tracks:
                    track_duration = getattr(track, 'duration', 0) or 0
                    total_duration_ms += track_duration
                    
                    tracks_list.append({
                        'title': getattr(track, 'title', 'Unknown'),
                        'id': getattr(track, 'ratingKey', None),
                        'track_number': getattr(track, 'index', None),
                        'duration': format_duration(track_duration) if track_duration else None
                    })
                details['tracks'] = tracks_list
                
                # Format total duration
                if total_duration_ms > 0:
                    # Convert milliseconds to seconds
                    seconds = total_duration_ms // 1000
                    
                    # Calculate days, hours, minutes, seconds
                    days = seconds // 86400
                    seconds %= 86400
                    hours = seconds // 3600
                    seconds %= 3600
                    minutes = seconds // 60
                    seconds %= 60
                    
                    # Format as [DDD:]HH:MM:SS, omitting days if 0
                    if days > 0:
                        details['duration'] = f"{days}:{hours:02d}:{minutes:02d}:{seconds:02d}"
                    else:
                        details['duration'] = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
            else:
                details['tracks_count'] = 0
                
        except Exception as e:
            details['summary'] = None
            details['tracks_count'] = 0
            details['error_details'] = str(e)
    elif media.type == 'track':
        details['artist'] = getattr(media, 'grandparentTitle', 'Unknown Artist')
        details['artist_id'] = getattr(media, 'grandparentRatingKey', None)
        details['album'] = getattr(media, 'parentTitle', 'Unknown Album')
        details['album_id'] = getattr(media, 'parentRatingKey', None)
        details['track_number'] = getattr(media, 'index', None)
        details['disc_number'] = getattr(media, 'parentIndex', None)
        details['year'] = getattr(media, 'year', None)
        details['rating'] = getattr(media, 'userRating', None) if hasattr(media, 'userRating') else getattr(media, 'rating', None)
        details['view_count'] = getattr(media, 'viewCount', 0)
        details['skip_count'] = getattr(media, 'skipCount', 0)
        
        # Remove fields not needed for tracks
        if 'studio' in details:
            del details['studio']
        if 'content_rating' in details:
            del details['content_rating']
        if 'summary' in details:
            del details['summary']
        
        # If track doesn't have year, try to get it from the album
        if details['year'] is None and hasattr(media, 'album') and callable(getattr(media, 'album', None)):
            try:
                album = media.album()
                details['year'] = getattr(album, 'year', None)
            except:
                pass
    
    # Add collections
    if hasattr(media, 'genres') and media.genres:
        details['genres'] = [genre.tag for genre in media.genres]
    
    if hasattr(media, 'directors') and media.directors:
        details['directors'] = [director.tag for director in media.directors]
    
    if hasattr(media, 'writers') and media.writers:
        details['writers'] = [writer.tag for writer in media.writers]
    
    if hasattr(media, 'actors') and media.actors:
        details['actors'] = [actor.tag for actor in media.actors]
    
    return details

def _watch_state(media):
    """Watched state of a single item, or episode/track counts for a container.

    plexapi's isPlayed is not usable for containers: shows and seasons report True only
    when fully watched, while albums and artists report True after any single play.
    """
    media_type = getattr(media, "type", None)
    if media_type in ("show", "season", "album"):
        watched_count = getattr(media, "viewedLeafCount", 0) or 0
        total_count = getattr(media, "leafCount", 0) or 0
    elif media_type == "artist":
        # Album rows already carry per-album counts; listing tracks times out on large artists.
        albums = media.albums()
        watched_count = sum(getattr(album, "viewedLeafCount", 0) or 0 for album in albums)
        total_count = sum(getattr(album, "leafCount", 0) or 0 for album in albums)
    else:
        watched = bool(media.isPlayed)
        return {"watched": watched, "watch_status": "watched" if watched else "unwatched"}

    if total_count > 0 and watched_count >= total_count:
        status = "watched"
    elif watched_count > 0:
        status = "partial"
    else:
        status = "unwatched"
    return {"watched": status == "watched", "watch_status": status,
            "watched_count": watched_count, "total_count": total_count}

@mcp.tool(annotations=DESTRUCTIVE)
async def media_set_watched_status(media_id: int, watched: bool, username: str = None) -> str:
    """Mark a Plex media item as watched or unwatched.

    Args:
        media_id: Plex rating key returned by media_search or media_get_details
        watched: True to mark the item watched, False to mark it unwatched
        username: Optional Plex username or profile title; omit for the configured account. Failed access returns an error.

    Movies, episodes and tracks change directly. Shows, seasons, albums and artists apply to
    every episode or track: watched means all of them, unwatched means none, so a partly
    watched one is always updated. Items already in the requested state are not rewritten,
    and the result is re-read from Plex to confirm it was saved.
    """
    def update():
        plex = server_for_user(connect_to_plex(), username=username)
        try:
            media = plex.fetchItem(media_id)
        except NotFound:
            media = None
        if media is None:
            return {"status": "error", "message": f"Media with ID {media_id} was not found"}

        method = "markPlayed" if watched else "markUnplayed"
        if not hasattr(media, "isPlayed") or not callable(getattr(media, method, None)):
            return {
                "status": "error",
                "message": f"Media with ID {media_id} does not support watched status",
                "media_id": getattr(media, "ratingKey", media_id),
                "title": getattr(media, "title", "Unknown"),
                "type": getattr(media, "type", "unknown"),
            }

        previous = _watch_state(media)
        changed = previous["watch_status"] != ("watched" if watched else "unwatched")
        if changed:
            getattr(media, method)()

        refreshed = plex.fetchItem(media_id)
        current = _watch_state(refreshed)
        result = {
            "media_id": getattr(refreshed, "ratingKey", media_id),
            "title": getattr(refreshed, "title", "Unknown"),
            "type": getattr(refreshed, "type", "unknown"),
            "previous_watched": previous["watched"],
            "previous_watch_status": previous["watch_status"],
            **current,
        }
        if current["watch_status"] != ("watched" if watched else "unwatched"):
            return {"status": "error", "message": "Plex did not persist the requested watched status",
                    "requested_watched": watched, **result}
        return {"status": "success", "changed": changed,
                "view_count": getattr(refreshed, "viewCount", 0) or 0, **result}

    try:
        return json.dumps(await asyncio.to_thread(update), indent=2)
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error setting watched status for media ID {media_id}: {str(e)}"
        }, indent=2)

@mcp.tool(annotations=DESTRUCTIVE)
def media_edit_metadata(media_title: str = None, library_name: str = None, 
                        new_title: str = None, new_summary: str = None, new_rating: float = None,
                        new_release_date: str = None,  # Add this parameter
                        new_genre: str = None, remove_genre: str = None,
                        new_director: str = None, new_studio: str = None,
                        new_tags: List[str] = None, media_id: int = None) -> str:
    """Edit metadata for a specific media item.
    
    Args:
        media_title: Title of the media to edit (optional if media_id is provided)
        library_name: Optional library name to limit search to
        new_title: New title for the item
        new_summary: New summary/description
        new_rating: New rating (0-10)
        new_release_date: New release date (YYYY-MM-DD)
        new_genre: New genre to add
        remove_genre: Genre to remove
        new_director: New director to add (movies only)
        new_studio: New studio to set
        new_tags: List of tags to add
        media_id: ID of the media to edit; use it when several items share a title
    """
    try:
        plex = connect_to_plex()
        
        media, problem = find_media(plex, media_id, media_title, library_name, exact=True)
        if problem:
            return problem
        changes_made = []
        
        # Use the appropriate mixin methods based on metadata field
        if new_title:
            try:
                media.editTitle(new_title)
                changes_made.append(f"title changed to '{new_title}'")
            except Exception as e:
                return failure(f"Error setting title: {str(e)}", changes_already_made=changes_made)
                
        if new_summary:
            try:
                media.editSummary(new_summary)
                changes_made.append("summary updated")
            except Exception as e:
                return failure(f"Error setting summary: {str(e)}", changes_already_made=changes_made)

        if new_rating is not None:
            try:
                media.rate(new_rating)
                changes_made.append(f"rating changed to {new_rating}")
            except Exception as e:
                return failure(f"Error setting rating: {str(e)}", changes_already_made=changes_made)
                
        if new_studio:
            try:
                if hasattr(media, 'editStudio'):
                    media.editStudio(new_studio)
                    changes_made.append(f"studio changed to '{new_studio}'")
                else:
                    return failure("This media type doesn't support changing the studio", changes_already_made=changes_made)
            except Exception as e:
                return failure(f"Error setting studio: {str(e)}", changes_already_made=changes_made)
        
        # Handle genres using the appropriate mixin methods
        if new_genre:
            try:
                if hasattr(media, 'addGenre'):
                    # Check if genre already exists
                    existing_genres = [g.tag.lower() for g in getattr(media, 'genres', [])]
                    if new_genre.lower() not in existing_genres:
                        media.addGenre(new_genre)
                        changes_made.append(f"added genre '{new_genre}'")
                else:
                    return failure("This media type doesn't support adding genres", changes_already_made=changes_made)
            except Exception as e:
                return failure(f"Error adding genre: {str(e)}", changes_already_made=changes_made)
                
        if remove_genre:
            try:
                if hasattr(media, 'removeGenre'):
                    # Find the genre object by tag name
                    matching_genres = [g for g in media.genres if g.tag.lower() == remove_genre.lower()]
                    if matching_genres:
                        media.removeGenre(matching_genres[0])
                        changes_made.append(f"removed genre '{remove_genre}'")
                else:
                    return failure("This media type doesn't support removing genres", changes_already_made=changes_made)
            except Exception as e:
                return failure(f"Error removing genre: {str(e)}", changes_already_made=changes_made)
        
        # Handle directors using the appropriate mixin methods
        if new_director and hasattr(media, 'addDirector'):
            try:
                # Check if director already exists
                existing_directors = [d.tag.lower() for d in getattr(media, 'directors', [])]
                if new_director.lower() not in existing_directors:
                    media.addDirector(new_director)
                    changes_made.append(f"added director '{new_director}'")
            except Exception as e:
                return failure(f"Error adding director: {str(e)}", changes_already_made=changes_made)
        

                # Add handling for release date
        if new_release_date:
            try:
                # Parse the date string (YYYY-MM-DD) to a datetime object
                from datetime import datetime
                date_obj = datetime.strptime(new_release_date, '%Y-%m-%d')
                if hasattr(media, 'editOriginallyAvailable'):
                    media.editOriginallyAvailable(date_obj)
                    changes_made.append(f"updated release date to '{new_release_date}'")
                else:
                    return failure("This media type doesn't support editing release dates", changes_already_made=changes_made)
            except Exception as e:
                return failure(f"Error updating release date: {str(e)}", changes_already_made=changes_made)
            
        # Handle tags/labels
        if new_tags:
            try:
                if hasattr(media, 'addLabel'):
                    existing_labels = {l.tag.casefold() for l in getattr(media, 'labels', [])}
                    added = [tag for tag in new_tags if tag.casefold() not in existing_labels]
                    if added:
                        # One call: each one resends the labels loaded earlier, so
                        # adding them one by one would drop the previous additions.
                        media.addLabel(added)
                        changes_made.extend(f"added tag '{tag}'" for tag in added)
                else:
                    return failure("This media type doesn't support adding tags/labels", changes_already_made=changes_made)
            except Exception as e:
                return failure(f"Error adding tags: {str(e)}", changes_already_made=changes_made)
        
        if not changes_made:
            return json.dumps({"status": "success", "message": f"No changes were made to '{media.title}'."}, indent=4)
        
        # Refresh to apply changes
        try:
            media.refresh()
        except Exception:
            # Changes might still be applied even if refresh fails
            pass
        
        return json.dumps({"status": "success", "message": f"Successfully updated metadata for '{media.title}'. Changes: {', '.join(changes_made)}."}, indent=4)
    except Exception as e:
        return failure(f"Error editing metadata: {str(e)}")

@mcp.tool(annotations=WRITE)
def media_get_artwork(media_title: str = None, media_id: int = None, library_name: str = None,
                         image_types: List[str] = ["poster"], output_format: str = "base64",
                         output_dir: str = "./") -> str:
    """Get images for a specific media item.
    
    Args:
        media_title: Title of the media to get images for (optional if media_id is provided)
        media_id: ID of the media to get images for (optional if media_title is provided)
        library_name: Optional library name to limit search to when using media_title
        image_types: List of image types to get (poster, art/background, logo, banner, thumb)
        output_format: Format to return image data in (base64, url, or file_path)
        output_dir: Directory to save images to with file_path. Over HTTP this requires MCP_FILES_DIR.
        URLs are returned without the Plex token, so opening them requires signing in to Plex.
    """
    try:
        plex = connect_to_plex()
        
        media, problem = find_media(plex, media_id, media_title, library_name)
        if problem:
            return problem
        
        # Map image types to their URL attributes and collection methods
        image_map = {
            "poster": {"url_attr": "thumbUrl", "collection_method": "posters"},
            "thumbnail": {"url_attr": "thumbUrl", "collection_method": "posters"},
            "thumb": {"url_attr": "thumbUrl", "collection_method": "posters"},
            "background": {"url_attr": "artUrl", "collection_method": "arts"},
            "art": {"url_attr": "artUrl", "collection_method": "arts"},
            "logo": {"url_attr": "logoUrl", "collection_method": "logos"},
            "banner": {"url_attr": "bannerUrl", "collection_method": "None"}
        }
        
        # Extract requested images
        result = {}
        
        for img_type in image_types:
            img_type = img_type.lower()
            if img_type not in image_map:
                result[img_type] = {"error": f"Invalid image type: {img_type}"}
                continue
            
            url_attr = image_map[img_type]["url_attr"]
            collection_method = image_map[img_type]["collection_method"]
            
            # Check if this attribute exists on the media object
            if not hasattr(media, url_attr):
                result[img_type] = {"error": f"This media item doesn't have {img_type} artwork"}
                continue
            
            img_url = getattr(media, url_attr)
            if not img_url:
                result[img_type] = {"error": f"No {img_type} artwork found for this media"}
                continue
            img_url = safety.without_token(img_url)
            
            # Get available artwork versions
            available_versions = []
            if collection_method != "None" and hasattr(media, collection_method) and callable(getattr(media, collection_method)):
                try:
                    available_versions = getattr(media, collection_method)()
                except:
                    pass
            
            # Handle different output formats
            if output_format == "url":
                result[img_type] = {
                    "filename": f"{media.title}_{img_type}.jpg",
                    "type": img_type,
                    "url": img_url,
                    "versions_available": len(available_versions)
                }
                continue
            
            # Get the image data
            import requests
            from urllib.parse import urljoin
            response = plex._session.get(img_url, headers={'X-Plex-Token': plex._token},
                                         timeout=30, allow_redirects=False)
            if response.is_redirect:
                # Follow without the token, which must stay on the Plex server
                response = requests.get(urljoin(img_url, response.headers['Location']), timeout=30)
            
            if response.status_code != 200:
                result[img_type] = {"error": f"Failed to download {img_type} image: HTTP {response.status_code}"}
                continue
            
            image_data = response.content
            
            # Handle file output
            if output_format == "file_path":
                # Save the file
                try:
                    file_path = safety.output_file(output_dir, f"{media.title}_{img_type}")
                    with open(file_path, 'wb') as f:
                        f.write(image_data)
                    result[img_type] = {
                        "filename": file_path,
                        "type": img_type,
                        "path": os.path.abspath(file_path),
                        "versions_available": len(available_versions)
                    }
                except Exception as e:
                    result[img_type] = {"error": f"Failed to save image file: {str(e)}"}
            
            # Handle base64 output
            elif output_format == "base64":
                import base64
                b64_data = base64.b64encode(image_data).decode('utf-8')
                result[img_type] = {
                    "filename": f"{media.title}_{img_type}.jpg",
                    "type": img_type,
                    "base64": b64_data,
                    "versions_available": len(available_versions)
                }
            
            else:
                result[img_type] = {"error": f"Invalid output format: {output_format}"}
        
        # Return all results
        return json.dumps(result, indent=4)
        
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error getting images: {str(e)}"}, indent=4)

@mcp.tool(annotations=DESTRUCTIVE)
def media_delete(media_title: str = None, media_id: int = None, library_name: str = None, confirm: bool = False) -> str:
    """Delete a media item from the Plex library.
    
    A title only deletes when it is the sole search result and matches exactly
    (ignoring case). Otherwise nothing is deleted and the candidates are returned
    with their IDs.
    
    A show, season, artist or album also deletes every episode or track in it. The first
    call only reports what would be deleted: show that to the user, and pass confirm=True
    only once they agree.
    
    Args:
        media_title: Exact title of the media to delete (optional if media_id is provided)
        media_id: ID of the media to delete (optional if media_title is provided)
        library_name: Optional library name to limit search to when using media_title
        confirm: Required to delete a show, season, artist or album
    """
    try:
        plex = connect_to_plex()
        
        media, problem = find_media(plex, media_id, media_title, library_name, exact=True)
        if problem:
            return problem
        
        # Collected first: they are unavailable once the item is gone
        children = {"show": "episodes", "season": "episodes", "artist": "tracks", "album": "tracks"}.get(media.type)
        items = getattr(media, children)() if children else [media]
        file_paths = [part.file for item in items for version in getattr(item, 'media', None) or []
                      for part in version.parts if part.file]
        contents = {f"{children}_count": len(items)} if children else {}
        if children and not confirm:
            return json.dumps({
                "status": "confirmation_required",
                "message": f"Nothing was deleted. This would delete the {media.type} '{media.title}' with "
                           f"{len(items)} {children}. Call again with media_id and confirm=True once the user agrees.",
                "media_id": media.ratingKey, "title": media.title, "type": media.type, **contents,
                "files_count": len(file_paths), "files_preview": file_paths[:20]
            }, indent=4)
        result = {"deleted": True, "title": media.title, "type": media.type, **contents, "files_on_disk": file_paths}
        media.delete()
        return json.dumps(result, indent=4)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error deleting media: {str(e)}"}, indent=4)

@mcp.tool(annotations=WRITE)
def media_set_artwork(media_title: str = None, library_name: str = None,
                          art_type: str = "poster", 
                          filepath: str = None, url: str = None,
                          lock: bool = False, media_id: int = None) -> str:
    """Set artwork for a specific media item.
    
    Args:
        media_title: Title of the media to set artwork for (optional if media_id is provided)
        library_name: Optional library name to limit search to
        art_type: Type of artwork to set (poster, background/art, logo)
        filepath: Path to the local image file
        url: URL to the image file
        lock: Whether to lock the artwork to prevent Plex from changing it
        media_id: ID of the media to set artwork for; use it when several items share a title
    """
    try:
        if not filepath and not url:
            return failure("Either filepath or url must be provided.")
            
        if filepath and url:
            return failure("Please provide either filepath OR url, not both.")
        
        # Normalize art type
        art_type = art_type.lower()
        valid_types = ["poster", "background", "art", "logo"]
        
        if art_type not in valid_types:
            return failure(f"Invalid art type: {art_type}. Supported types: {', '.join(valid_types)}")
        
        if filepath:
            filepath = safety.image_file(filepath)
        else:
            safety.image_url(url)
        
        # Map art types to their upload methods
        upload_map = {
            "poster": "uploadPoster",
            "background": "uploadArt",
            "art": "uploadArt",
            "logo": "uploadLogo"
        }
        
        # Map art types to their lock methods
        lock_map = {
            "poster": "lockPoster",
            "background": "lockArt",
            "art": "lockArt",
            "logo": "lockLogo"
        }
        
        plex = connect_to_plex()
        
        media, problem = find_media(plex, media_id, media_title, library_name, exact=True)
        if problem:
            return problem
        
        # Check if the object supports this art type
        upload_method = upload_map.get(art_type)
        if not hasattr(media, upload_method):
            return failure(f"This media item doesn't support setting {art_type} artwork.")
        
        # Upload the artwork
        upload_fn = getattr(media, upload_method)
        
        if filepath:
            upload_fn(filepath=filepath)
        else:  # url
            upload_fn(url=url)
        
        # Lock the artwork if requested
        if lock:
            lock_method = lock_map.get(art_type)
            if hasattr(media, lock_method):
                lock_fn = getattr(media, lock_method)
                lock_fn()
                return json.dumps({"status": "success", "message": f"Successfully set and locked {art_type} artwork for '{media.title}'."}, indent=4)
        
        return json.dumps({"status": "success", "message": f"Successfully set {art_type} artwork for '{media.title}'."}, indent=4)
    except Exception as e:
        return failure(f"Error setting {art_type} artwork: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
def media_list_available_artwork(media_title: str = None, media_id: int = None, library_name: str = None, art_type: str = "poster") -> str:
    """List all available artwork for a specific media item.
    
    Args:
        media_title: Title of the media to list artwork for (optional if media_id is provided)
        media_id: ID of the media to list artwork for (optional if media_title is provided)
        library_name: Optional library name to limit search to when using media_title
        art_type: Type of artwork to list (poster, background/art, logo)
    """
    try:
        # Normalize art type
        art_type = art_type.lower()
        
        # Map art types to their methods that return available artwork
        art_methods = {
            "poster": "posters",
            "background": "arts", 
            "art": "arts",
            "logo": "logos"
        }
        
        if art_type not in art_methods:
            return json.dumps({"status": "error", "message": f"Invalid art type: {art_type}. Supported types: {', '.join(art_methods.keys())}"}, indent=4)
        
        plex = connect_to_plex()
        
        media, problem = find_media(plex, media_id, media_title, library_name)
        if problem:
            return problem
        
        # Check if the object supports this art type
        art_method = art_methods.get(art_type)
        if not hasattr(media, art_method):
            return json.dumps({"status": "error", "message": f"This media item doesn't support {art_type} artwork"}, indent=4)
        
        # Get available artwork safely
        try:
            get_art_fn = getattr(media, art_method)
            artwork_list = get_art_fn()
            
            if not artwork_list:
                return json.dumps({"status": "error", "message": f"No {art_type} artwork found for media"}, indent=4)
            
            # Build response as JSON
            artwork_info = []
            
            for i, art in enumerate(artwork_list, 1):
                art_data = {
                    "index": i,
                    "provider": getattr(art, 'provider', 'Unknown'),
                    "url": getattr(art, 'key', None),
                    "selected": getattr(art, 'selected', False),
                    "rating_key": getattr(art, 'ratingKey', None) if hasattr(art, 'ratingKey') else None
                }
                artwork_info.append(art_data)
                
            return json.dumps({
                "media_title": getattr(media, 'title', 'Unknown'),
                "media_id": getattr(media, 'ratingKey', None),
                "art_type": art_type,
                "count": len(artwork_info),
                "artwork": artwork_info
            }, indent=4)
        except Exception as art_error:
            return json.dumps({"status": "error", "message": f"Error retrieving {art_type} artwork: {str(art_error)}"}, indent=4)
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Error listing {art_type} artwork: {str(e)}"}, indent=4)