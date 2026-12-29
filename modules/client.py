"""
Client-related functions for Plex Media Server.
Provides tools to connect to clients and control media playback.
"""
import json
import time
from typing import Optional, Any, Tuple

from modules import mcp, connect_to_plex, READ_ONLY, WRITE
from modules.lookup import find_media
from plexapi.client import PlexClient


# Volume of each client before it was muted, so unmute can restore it.
_volume_before_mute = {}


def _client_session(plex, client):
    """Return the session playing on a client, or None."""
    machine_id = getattr(client, 'machineIdentifier', '')
    return next((s for s in plex.sessions()
                 if getattr(getattr(s, 'player', None), 'machineIdentifier', None) == machine_id), None)


def _session_timeline(session, client_name):
    offset = getattr(session, 'viewOffset', 0) or 0
    duration = getattr(session, 'duration', 0) or 0
    return json.dumps({
        "status": "success",
        "client_name": client_name,
        "source": "session",
        "timeline": {
            "state": getattr(session.player, 'state', 'Unknown'),
            "time": offset,
            "duration": duration,
            "progress": round(offset / duration * 100, 2) if duration else 0,
            "title": getattr(session, 'title', 'Unknown'),
            "type": getattr(session, 'type', 'Unknown'),
        }
    }, indent=2)


def _not_controllable(requested, found_name):
    message = (f"Client '{found_name}' is registered but cannot be reached for control." if found_name else
               f"No client found matching '{requested}'. Use client_list to see available clients.")
    return json.dumps({"status": "error", "message": message})


def _find_client(plex, client_identifier: str) -> Tuple[Optional[Any], Optional[Any], Optional[str]]:
    """Find a client by name or machineIdentifier and return a controllable client.

    Controlling a client sends it the owner's Plex token. Sessions can belong to other
    users, and report their own address, so a session is never enough to connect: only
    players registered to the owner's account are, at the address plex.tv has for them.

    Args:
        plex: PlexServer instance
        client_identifier: Client name or machineIdentifier
        
    Returns:
        Tuple of (client, session, client_name) where:
        - client: The controllable PlexClient if found, None otherwise
        - session: The active session if found, None otherwise  
        - client_name: The display name of the client found

    Raises ValueError when several devices match.
    """
    devices = {}  # By machineIdentifier: a playing device and its registration are one
    for s in plex.sessions():
        player = getattr(s, 'player', None)
        if player:
            machine_id = getattr(player, 'machineIdentifier', None) or f"session {len(devices) + 1}"
            devices.setdefault(machine_id, {'name': getattr(player, 'title', None) or '', 'session': s})
    
    try:
        resources = plex.myPlexAccount().resources()
    except Exception:
        resources = []
    for resource in resources:
        machine_id = getattr(resource, 'clientIdentifier', None)
        # Resources also include devices that others share with this account
        if (machine_id and 'player' in (getattr(resource, 'provides', '') or '').lower()
                and getattr(resource, 'owned', False) is True):
            device = devices.setdefault(machine_id, {'name': getattr(resource, 'name', None) or '', 'session': None})
            device['resource'] = resource
    
    wanted = client_identifier.strip().casefold()
    if not wanted:
        raise ValueError("A client name is required")
    found = ([key for key in devices if key.casefold() == wanted]
             or [key for key, device in devices.items() if device['name'].casefold() == wanted]
             or [key for key, device in devices.items() if wanted in device['name'].casefold()])
    if not found:
        return None, None, None
    if len(found) > 1:
        raise ValueError(f"Several clients match '{client_identifier}', nothing was done. Use one of these "
                         "machineIdentifiers: " + ", ".join(f"{key} ({devices[key]['name']})" for key in found))
    
    device = devices[found[0]]
    for conn in getattr(device.get('resource'), 'connections', None) or []:
        uri = getattr(conn, 'uri', '')
        if getattr(conn, 'local', False) and uri:
            try:
                client = PlexClient(baseurl=uri, token=plex._token, server=plex)
            except Exception:
                continue
            return client, device['session'], device['name']
    return None, device['session'], device['name']

@mcp.tool(annotations=READ_ONLY)
def client_list(include_details: bool = True, active_only: bool = False) -> str:
    """List all available Plex clients including idle players.
    
    Uses myPlexAccount.resources() to discover all players (both active and idle),
    not just those with active sessions.
    
    Args:
        include_details: Whether to include detailed information about each client
        active_only: If True, only return clients that are currently playing or paused
    
    Returns:
        List of clients with user info. Use machineIdentifier for reliable client control.
    """
    try:
        plex = connect_to_plex()
        
        # Get sessions for active playback info
        sessions = plex.sessions()
        session_info = {}
        for session in sessions:
            if hasattr(session, 'player') and session.player:
                player = session.player
                machine_id = getattr(player, 'machineIdentifier', None)
                if machine_id:
                    username = "Unknown"
                    if hasattr(session, 'usernames') and session.usernames:
                        username = session.usernames[0]
                    
                    session_info[machine_id] = {
                        "user": username,
                        "media_title": getattr(session, 'title', 'Unknown'),
                        "media_type": getattr(session, 'type', 'unknown'),
                        "state": getattr(player, 'state', 'unknown'),
                        "address": getattr(player, 'address', None)
                    }
        
        # Use myPlexAccount.resources() to find all available players
        account = plex.myPlexAccount()
        resources = account.resources()
        
        result = []
        for resource in resources:
            provides = getattr(resource, 'provides', '') or ''
            # Only include resources that provide player capability
            if 'player' not in provides.lower():
                continue
            
            machine_id = getattr(resource, 'clientIdentifier', '')
            resource_name = getattr(resource, 'name', 'Unknown')
            presence = getattr(resource, 'presence', False)
            platform = getattr(resource, 'platform', 'Unknown')
            product = getattr(resource, 'product', 'Unknown')
            
            # Get local connection URI
            local_uri = None
            if hasattr(resource, 'connections') and resource.connections:
                for conn in resource.connections:
                    if getattr(conn, 'local', False):
                        local_uri = getattr(conn, 'uri', None)
                        break
            
            # Check if this client has an active session
            info = session_info.get(machine_id, {})
            state = info.get("state", "idle" if presence else "offline")
            is_active = state in ("playing", "paused")
            
            # Skip non-active clients if active_only is requested
            if active_only and not is_active:
                continue
            
            if include_details:
                client_data = {
                    "machineIdentifier": machine_id,
                    "name": resource_name,
                    "online": presence,
                    "active": is_active,
                    "user": info.get("user"),
                    "state": state,
                    "nowPlaying": info.get("media_title"),
                    "platform": platform,
                    "product": product,
                    "provides": provides,
                    "address": local_uri or info.get("address"),
                    "controllable": local_uri is not None and presence
                }
                result.append(client_data)
            else:
                result.append({
                    "machineIdentifier": machine_id, 
                    "name": resource_name,
                    "online": presence,
                    "active": is_active
                })
        
        if not result:
            return json.dumps({
                "status": "success",
                "message": "No player clients found in your Plex account.",
                "count": 0,
                "clients": []
            })
        
        # Sort: online first, then by name
        result.sort(key=lambda x: (not x.get("online", False), x.get("name", "").lower()))
            
        return json.dumps({
            "status": "success",
            "message": f"Found {len(result)} player clients",
            "count": len(result),
            "note": "Use machineIdentifier or name for client control. Only 'online' clients with an address are controllable.",
            "clients": result
        }, indent=2)
            
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error listing clients: {str(e)}"
        })

@mcp.tool(annotations=READ_ONLY)
def client_get_details(client_name: str) -> str:
    """Get detailed information about a specific Plex client.
    
    Args:
        client_name: Name or machineIdentifier of the client to get details for
    
    Returns:
        Dictionary containing client details
    """
    try:
        plex = connect_to_plex()
        
        # Find the client
        client, session, client_found_name = _find_client(plex, client_name)
        
        # Use session player info if no controllable client
        if client is None and session is not None:
            player = session.player
            client_details = {
                "machineIdentifier": getattr(player, 'machineIdentifier', 'Unknown'),
                "name": getattr(player, 'title', 'Unknown'),
                "device": getattr(player, 'device', 'Unknown'),
                "product": getattr(player, 'product', 'Unknown'),
                "platform": getattr(player, "platform", "Unknown"),
                "state": getattr(player, "state", "Unknown"),
                "address": getattr(player, "address", "Unknown"),
                "controllable": False,
                "note": "This client is only visible via active session"
            }
            return json.dumps({
                "status": "success",
                "client": client_details
            }, indent=2)
        
        if client is None:
            return _not_controllable(client_name, client_found_name)
            
        client_details = {
            "machineIdentifier": getattr(client, 'machineIdentifier', 'Unknown'),
            "name": client.title,
            "device": getattr(client, 'device', 'Unknown'),
            "deviceClass": getattr(client, "deviceClass", "Unknown"),
            "model": getattr(client, "model", "Unknown"),
            "product": getattr(client, 'product', 'Unknown'),
            "version": getattr(client, 'version', 'Unknown'),
            "platform": getattr(client, "platform", "Unknown"),
            "platformVersion": getattr(client, "platformVersion", "Unknown"),
            "state": getattr(client, "state", "Unknown"),
            "protocolCapabilities": getattr(client, "protocolCapabilities", []),
            "address": getattr(client, "address", None) or getattr(client, "_baseurl", "Unknown"),
            "local": getattr(client, "local", None),
            "protocol": getattr(client, "protocol", "plex"),
            "protocolVersion": getattr(client, "protocolVersion", "Unknown"),
            "vendor": getattr(client, "vendor", "Unknown"),
            "controllable": True
        }
        
        return json.dumps({
            "status": "success",
            "client": client_details
        }, indent=2)
            
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error getting client details: {str(e)}"
        })

@mcp.tool(annotations=READ_ONLY)
def client_get_timelines(client_name: str) -> str:
    """Get the current timeline information for a specific Plex client.
    
    Args:
        client_name: Name or machineIdentifier of the client to get timeline for
    
    Returns:
        Timeline information for the client
    """
    try:
        plex = connect_to_plex()
        
        # Find the client
        client, session, client_found_name = _find_client(plex, client_name)
        
        # If we only have a session (no controllable client), use session info
        if client is None and session is not None:
            return _session_timeline(session, client_found_name)
        
        if client is None:
            return _not_controllable(client_name, client_found_name)
            
        # Try to get timeline from client
        try:
            timeline = client.timeline
            
            if timeline is None:
                active = _client_session(plex, client)
                if active is not None:
                    return _session_timeline(active, client_found_name)
                
                return json.dumps({
                    "status": "info",
                    "message": f"Client '{client_found_name}' is not currently playing any media.",
                    "client_name": client_found_name
                })
                
            # Process timeline data
            timeline_data = {
                "type": getattr(timeline, 'type', 'Unknown'),
                "state": getattr(timeline, 'state', 'Unknown'),
                "time": getattr(timeline, 'time', 0),
                "duration": getattr(timeline, 'duration', 0),
                "progress": round((timeline.time / timeline.duration * 100) if timeline.duration else 0, 2),
                "key": getattr(timeline, "key", None),
                "ratingKey": getattr(timeline, "ratingKey", None),
                "playQueueItemID": getattr(timeline, "playQueueItemID", None),
                "playbackRate": getattr(timeline, "playbackRate", 1),
                "shuffled": getattr(timeline, "shuffled", False),
                "repeated": getattr(timeline, "repeated", 0),
                "muted": getattr(timeline, "muted", False),
                "volume": getattr(timeline, "volume", None),
                "title": getattr(timeline, "title", None),
                "guid": getattr(timeline, "guid", None),
            }
            
            return json.dumps({
                "status": "success",
                "client_name": client_found_name,
                "source": "timeline",
                "timeline": timeline_data
            }, indent=2)
        except Exception:
            active = _client_session(plex, client)
            if active is not None:
                return _session_timeline(active, client_found_name)
            
            return json.dumps({
                "status": "warning",
                "message": f"Unable to get timeline information for client '{client_found_name}'. The client may not be responding.",
                "client_name": client_found_name
            })
            
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error getting client timeline: {str(e)}"
        })

@mcp.tool(annotations=WRITE)
def client_start_playback(media_title: str = None, client_name: str = None, 
                        offset: int = 0, library_name: str = None, 
                        rating_key: int = None) -> str:
    """Start playback of media on a specified client.
    
    Args:
        media_title: Title of the media to play (optional if rating_key is provided)
        client_name: Optional name of the client to play on (will prompt if not provided)
        offset: Optional time offset in milliseconds to start from
        library_name: Optional name of the library to search in
        rating_key: Optional specific rating key (ID) of the media to play
    """
    try:
        plex = connect_to_plex()
        
        media, problem = find_media(plex, rating_key, media_title, library_name)
        if problem:
            return problem
        
        # If no client name specified, list available clients
        if not client_name:
            try:
                account = plex.myPlexAccount()
                resources = account.resources()
                
                client_list = []
                for r in resources:
                    provides = getattr(r, 'provides', '') or ''
                    if 'player' not in provides.lower():
                        continue
                    presence = getattr(r, 'presence', False)
                    if presence:  # Only show online clients
                        local_uri = None
                        if hasattr(r, 'connections') and r.connections:
                            for conn in r.connections:
                                if getattr(conn, 'local', False):
                                    local_uri = conn.uri
                                    break
                        if local_uri:
                            client_list.append({
                                "name": r.name,
                                "platform": getattr(r, 'platform', 'Unknown')
                            })
                
                if not client_list:
                    return json.dumps({
                        "status": "error",
                        "message": "No controllable clients are currently online."
                    })
                
                return json.dumps({
                    "status": "client_selection",
                    "message": "Please specify a client to play on using the client_name parameter",
                    "available_clients": client_list
                }, indent=2)
            except Exception as e:
                return json.dumps({
                    "status": "error",
                    "message": f"Error discovering clients: {str(e)}"
                })
        
        # Try to find the client
        client, session, client_found_name = _find_client(plex, client_name)
        
        if client is None:
            if session is not None:
                return json.dumps({
                    "status": "error",
                    "message": f"Client '{client_found_name}' does not support playback control. Only session stop is available."
                })
            return _not_controllable(client_name, client_found_name)
        
        # STOP current playback if session exists to ensure a clean transition
        if session:
            try:
                client.stop()
                time.sleep(1)
            except Exception:
                # Continue if stop fails (client might already be idle but session still active)
                pass
        
        # Start playback
        media_type = getattr(media, 'type', 'unknown')
        title = getattr(media, 'title', 'Unknown')
        
        formatted_title = title
        if media_type == 'episode':
            show = getattr(media, 'grandparentTitle', 'Unknown Show')
            season = getattr(media, 'parentIndex', '?')
            episode = getattr(media, 'index', '?')
            formatted_title = f"{show} - S{season}E{episode} - {title}"
        elif hasattr(media, 'year') and media.year:
            formatted_title = f"{title} ({media.year})"
        
        try:
            client.playMedia(media, offset=offset)
            
            return json.dumps({
                "status": "success",
                "message": f"Started playback of '{formatted_title}' on {client_found_name}",
                "media": {
                    "title": title,
                    "type": media_type,
                    "formatted_title": formatted_title,
                    "rating_key": getattr(media, 'ratingKey', None)
                },
                "client": client_found_name,
                "offset": offset
            }, indent=2)
        except Exception as e:
            return json.dumps({
                "status": "error",
                "message": f"Error starting playback: {str(e)}"
            })
    
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error setting up playback: {str(e)}"
        })

@mcp.tool(annotations=WRITE)
def client_control_playback(client_name: str, action: str, 
                         parameter: int = None, media_type: str = 'video') -> str:
    """Control playback on a specified client.
    
    Args:
        client_name: Name of the client to control (use machine identifier or title from client_list)
        action: Action to perform (play, pause, stop, skipNext, skipPrevious, 
                stepForward, stepBack, seekTo, seekForward, seekBack, mute, unmute, setVolume)
        parameter: Parameter for actions that require it (like setVolume or seekTo).
                For unmute, an optional volume; by default the level before mute is restored.
        media_type: Type of media being controlled ('video', 'music', or 'photo')
    """
    try:
        plex = connect_to_plex()
        
        # Validate action
        valid_actions = [
            'play', 'pause', 'stop', 'skipNext', 'skipPrevious', 
            'stepForward', 'stepBack', 'seekTo', 'seekForward', 'seekBack',
            'mute', 'unmute', 'setVolume'
        ]
        
        if action not in valid_actions:
            return json.dumps({
                "status": "error",
                "message": f"Invalid action '{action}'. Valid actions are: {', '.join(valid_actions)}"
            })
        
        # Check if parameter is needed but not provided
        actions_needing_parameter = ['seekTo', 'setVolume']
        if action in actions_needing_parameter and parameter is None:
            return json.dumps({
                "status": "error",
                "message": f"Action '{action}' requires a parameter value."
            })
            
        # Validate media type
        valid_media_types = ['video', 'music', 'photo']
        if media_type not in valid_media_types:
            return json.dumps({
                "status": "error",
                "message": f"Invalid media type '{media_type}'. Valid types are: {', '.join(valid_media_types)}"
            })
        
        # Find the client using the centralized lookup
        client, session, client_found_name = _find_client(plex, client_name)
        
        # If we found a session but no controllable client
        if client is None and session is not None:
            # Limited actions available via session
            if action == 'stop':
                try:
                    session.stop(reason='Stopped via Plex MCP Server')
                    return json.dumps({
                        "status": "success",
                        "message": f"Successfully stopped playback on '{client_found_name}'",
                        "action": action,
                        "client": client_found_name,
                        "note": "Session terminated (client does not support direct playback control)"
                    }, indent=2)
                except Exception as e:
                    return json.dumps({
                        "status": "error",
                        "message": f"Error stopping session: {str(e)}"
                    })
            else:
                return json.dumps({
                    "status": "error",
                    "message": f"Client '{client_found_name}' is playing but does not support direct playback control. Only 'stop' is available for this client.",
                    "available_actions": ["stop"],
                    "note": "This client is visible in sessions but not controllable. It may not be advertising its control endpoint to the server."
                })
        
        # If no client found at all
        if client is None:
            return _not_controllable(client_name, client_found_name)
        
        # Check if the client has playback control capability
        capabilities = getattr(client, 'protocolCapabilities', []) or []
        if isinstance(capabilities, str):
            capabilities = [capabilities]
        
        # Some clients don't report capabilities but still work
        # So we'll try anyway and catch errors
        
        # Perform the requested action
        try:
            # Transport controls
            if action == 'play':
                client.play(mtype=media_type)
            elif action == 'pause':
                client.pause(mtype=media_type)
            elif action == 'stop':
                client.stop(mtype=media_type)
            elif action == 'skipNext':
                client.skipNext(mtype=media_type)
            elif action == 'skipPrevious':
                client.skipPrevious(mtype=media_type)
            elif action == 'stepForward':
                client.stepForward(mtype=media_type)
            elif action == 'stepBack':
                client.stepBack(mtype=media_type)
            
            # Seeking
            elif action == 'seekTo':
                # Parameter should be milliseconds
                client.seekTo(parameter, mtype=media_type)
            elif action == 'seekForward':
                # Default to 30 seconds if no parameter
                seconds = parameter if parameter is not None else 30
                try:
                    current_time = client.timeline.time if client.timeline else 0
                    client.seekTo(current_time + (seconds * 1000), mtype=media_type)
                except:
                    return json.dumps({
                        "status": "error",
                        "message": "Unable to get current playback position for seeking forward"
                    })
            elif action == 'seekBack':
                # Default to 30 seconds if no parameter
                seconds = parameter if parameter is not None else 30
                try:
                    current_time = client.timeline.time if client.timeline else 0
                    seek_time = max(0, current_time - (seconds * 1000))
                    client.seekTo(seek_time, mtype=media_type)
                except:
                    return json.dumps({
                        "status": "error",
                        "message": "Unable to get current playback position for seeking back"
                    })
            
            # Volume controls
            elif action == 'mute':
                try:
                    level = client.timeline.volume
                except Exception:
                    level = None
                client.setVolume(0, mtype=media_type)
                if level:
                    _volume_before_mute[client.machineIdentifier] = level
            elif action == 'unmute':
                level = parameter if parameter is not None else _volume_before_mute.get(client.machineIdentifier)
                if level is None or not 0 <= level <= 100:
                    return json.dumps({
                        "status": "error",
                        "message": "The volume before mute is unknown. Pass parameter with a volume from 0 to 100."
                    })
                client.setVolume(level, mtype=media_type)
                _volume_before_mute.pop(client.machineIdentifier, None)
            elif action == 'setVolume':
                # Parameter should be 0-100
                if parameter < 0 or parameter > 100:
                    return json.dumps({
                        "status": "error",
                        "message": "Volume must be between 0 and 100"
                    })
                client.setVolume(parameter, mtype=media_type)
            
            # Check timeline to confirm the action (may take a moment to update)
            time.sleep(0.5)  # Give a short delay for state to update
            
            # Get updated timeline info
            timeline_data = None
            try:
                timeline = client.timeline
                if timeline:
                    timeline_data = {
                        "state": getattr(timeline, "state", "unknown"),
                        "time": getattr(timeline, "time", 0),
                        "duration": getattr(timeline, "duration", 0),
                        "volume": getattr(timeline, "volume", None),
                        "muted": getattr(timeline, "muted", None)
                    }
            except:
                pass
            
            return json.dumps({
                "status": "success",
                "message": f"Successfully performed action '{action}' on client '{client_found_name}'",
                "action": action,
                "client": client_found_name,
                "parameter": parameter,
                "timeline": timeline_data
            }, indent=2)
            
        except Exception as e:
            return json.dumps({
                "status": "error",
                "message": f"Error controlling playback: {str(e)}"
            })
    
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error setting up playback control: {str(e)}"
        })

@mcp.tool(annotations=WRITE)
def client_navigate(client_name: str, action: str) -> str:
    """Navigate a Plex client interface.
    
    Args:
        client_name: Name or machineIdentifier of the client to navigate
        action: Navigation action to perform (moveUp, moveDown, moveLeft, moveRight, 
                select, back, home, contextMenu)
    """
    try:
        plex = connect_to_plex()
        
        # Validate action
        valid_actions = [
            'moveUp', 'moveDown', 'moveLeft', 'moveRight',
            'select', 'back', 'home', 'contextMenu'
        ]
        
        if action not in valid_actions:
            return json.dumps({
                "status": "error",
                "message": f"Invalid navigation action '{action}'. Valid actions are: {', '.join(valid_actions)}"
            })
        
        # Find the client
        client, session, client_found_name = _find_client(plex, client_name)
        
        if client is None:
            if session is not None:
                return json.dumps({
                    "status": "error",
                    "message": f"Client '{client_found_name}' does not support navigation control."
                })
            return _not_controllable(client_name, client_found_name)
        
        # Check if the client has navigation capability
        capabilities = getattr(client, 'protocolCapabilities', []) or []
        if "navigation" not in capabilities:
            return json.dumps({
                "status": "error",
                "message": f"Client '{client_found_name}' does not support navigation control."
            })
        
        # Perform the requested action
        try:
            if action == 'moveUp':
                client.moveUp()
            elif action == 'moveDown':
                client.moveDown()
            elif action == 'moveLeft':
                client.moveLeft()
            elif action == 'moveRight':
                client.moveRight()
            elif action == 'select':
                client.select()
            elif action == 'back':
                client.goBack()
            elif action == 'home':
                client.goToHome()
            elif action == 'contextMenu':
                client.contextMenu()
            
            return json.dumps({
                "status": "success",
                "message": f"Successfully performed navigation action '{action}' on client '{client_found_name}'",
                "action": action,
                "client": client_found_name
            }, indent=2)
            
        except Exception as e:
            return json.dumps({
                "status": "error",
                "message": f"Error navigating client: {str(e)}"
            })
    
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error setting up client navigation: {str(e)}"
        })

@mcp.tool(annotations=WRITE)
def client_set_streams(client_name: str, audio_stream_id: str = None, 
                    subtitle_stream_id: str = None, video_stream_id: str = None) -> str:
    """Set audio, subtitle, or video streams for current playback on a client.
    
    Args:
        client_name: Name or machineIdentifier of the client to set streams for
        audio_stream_id: ID of the audio stream to switch to
        subtitle_stream_id: ID of the subtitle stream to switch to, use '0' to disable
        video_stream_id: ID of the video stream to switch to
    """
    try:
        plex = connect_to_plex()
        
        # Check if at least one stream ID is provided
        if audio_stream_id is None and subtitle_stream_id is None and video_stream_id is None:
            return json.dumps({
                "status": "error",
                "message": "At least one stream ID (audio, subtitle, or video) must be provided."
            })
        
        # Find the client
        client, session, client_found_name = _find_client(plex, client_name)
        
        if client is None:
            if session is not None:
                return json.dumps({
                    "status": "error",
                    "message": f"Client '{client_found_name}' does not support stream selection."
                })
            return _not_controllable(client_name, client_found_name)
        
        # Check if client is currently playing
        try:
            timeline = client.timeline
            if timeline is None or not hasattr(timeline, 'state') or timeline.state != 'playing':
                if _client_session(plex, client) is None:
                    return json.dumps({
                        "status": "error",
                        "message": f"Client '{client_found_name}' is not currently playing any media."
                    })
        except Exception:
            return json.dumps({
                "status": "error",
                "message": f"Unable to get playback status for client '{client_found_name}'."
            })
        
        # Set streams
        changed_streams = []
        try:
            if audio_stream_id is not None:
                client.setAudioStream(audio_stream_id)
                changed_streams.append(f"audio to {audio_stream_id}")
            
            if subtitle_stream_id is not None:
                client.setSubtitleStream(subtitle_stream_id)
                changed_streams.append(f"subtitle to {subtitle_stream_id}")
            
            if video_stream_id is not None:
                client.setVideoStream(video_stream_id)
                changed_streams.append(f"video to {video_stream_id}")
            
            return json.dumps({
                "status": "success",
                "message": f"Successfully set streams for '{client_found_name}': {', '.join(changed_streams)}",
                "client": client_found_name,
                "changes": {
                    "audio_stream": audio_stream_id if audio_stream_id is not None else None,
                    "subtitle_stream": subtitle_stream_id if subtitle_stream_id is not None else None,
                    "video_stream": video_stream_id if video_stream_id is not None else None
                }
            }, indent=2)
        except Exception as e:
            return json.dumps({
                "status": "error",
                "message": f"Error setting streams: {str(e)}"
            })
    
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error setting up stream selection: {str(e)}"
        })