from modules import mcp, connect_to_plex, DESTRUCTIVE, READ_ONLY, WRITE
import json
import asyncio
from modules.lookup import failure, find_section
from modules.safety import redact

@mcp.tool(annotations=READ_ONLY)
def server_get_plex_logs(num_lines: int = 100, log_type: str = "server", start_line: int = None, list_files: bool = False, search_term: str = None) -> str:
    """Get Plex server logs.
    
    Args:
        num_lines: Number of log lines (or matches) to retrieve (default: 100)
        log_type: Type of log to retrieve (server, scanner, transcoder, updater) or specific filename/partial match
        start_line: Starting line number to retrieve (0-indexed). If None, retrieves last num_lines.
        list_files: If True, lists all available log files instead of content.
        search_term: Text to search for in the logs. If provided, returns matching lines with line numbers.
        
    Returns:
        String containing log lines, search results, or file list.
    """
    try:
        import zipfile
        import tempfile
        
        plex = connect_to_plex()
            
        # Function to process the zip file
        def process_zip(zip_ref):
            all_files = zip_ref.namelist()
            
            # If list_files is requested, just return the list
            if list_files:
                file_list = sorted(all_files)
                return "Available log files:\n" + "\n".join(f"- {f}" for f in file_list)
                
            # Determine which file to read
            log_file_path = None
            
            # 1. Try mapping for known types
            log_type_map = {
                'server': 'Plex Media Server.log',
                'scanner': 'Plex Media Scanner.log',
                'transcoder': 'Plex Transcoder Statistics.log',
                'updater': 'Plex Update Service.log',
                'tuner': 'Plex Tuner Service.log',
                'scanner-deep-analysis': 'Plex Media Scanner Deep Analysis.log',
                'credits': 'Plex Media Scanner Credits.log',
                'chapter-thumbnails': 'Plex Media Scanner Chapter Thumbnails.log',
                'crash-uploader': 'Plex Crash Uploader.log'
            }
            
            target_name = log_type_map.get(log_type.lower(), log_type)
            
            # 2. Try exact match in zip
            if target_name in all_files:
                log_file_path = target_name
            else:
                # 3. Try case-insensitive exact match
                for f in all_files:
                    if f.lower() == target_name.lower():
                        log_file_path = f
                        break
                
                # 4. Try partial match / suffix (e.g. searching for ".1.log")
                if not log_file_path:
                    candidates = []
                    for f in all_files:
                        if target_name.lower() in f.lower():
                            candidates.append(f)
                    
                    if len(candidates) == 1:
                        log_file_path = candidates[0]
                    elif len(candidates) > 1:
                        # Prefer exact suffix match if possible? Or just return the first/shortest?
                        # Let's try to match if the user provided extension like .1.log
                        for c in candidates:
                            if c.endswith(target_name) or c.lower().endswith(target_name.lower()):
                                log_file_path = c
                                break
                        if not log_file_path:
                            # Default to first candidate
                            log_file_path = candidates[0]

            if not log_file_path:
                return f"Could not find log file matching '{log_type}'. Available files:\n" + "\n".join(all_files[:20]) + ("\n..." if len(all_files) > 20 else "")

            # Read the file
            with zip_ref.open(log_file_path) as f:
                content = redact(f.read().decode('utf-8', errors='ignore'), plex._token)
                
            lines = content.splitlines()
            total_lines = len(lines)
            
            # Handle Search
            if search_term:
                matches = []
                search_lower = search_term.lower()
                for i, line in enumerate(lines):
                    if search_lower in line.lower():
                        matches.append(f"Line {i+1}: {line}")
                        
                # Pagination/Limits for search results
                # Only use start_line if provided, otherwise show first X matches? 
                # Or use num_lines to limit count.
                
                total_matches = len(matches)
                if total_matches == 0:
                    return f"No matches found for '{search_term}' in {log_file_path}."
                
                start_idx = start_line if start_line is not None else 0
                end_idx = min(start_idx + num_lines, total_matches)
                
                result_lines = matches[start_idx:end_idx]
                
                header = f"Search results for '{search_term}' in {log_file_path} (Matches {start_idx+1}-{end_idx} of {total_matches}):\n\n"
                return header + "\n".join(result_lines)

            # Handle Standard Line Reading
            if start_line is not None:
                # Specific range requested
                start_idx = max(0, start_line)
                end_idx = min(start_idx + num_lines, total_lines)
                result_lines = lines[start_idx:end_idx]
                range_desc = f"lines {start_idx+1}-{end_idx}"
            else:
                # Tail requested (default)
                # If num_lines >= total, return all. Else return last num_lines
                if num_lines >= total_lines:
                    result_lines = lines
                    range_desc = f"all {total_lines} lines"
                else:
                    result_lines = lines[-num_lines:]
                    range_desc = f"last {len(result_lines)} lines"

            return f"Log: {log_file_path} ({range_desc} of {total_lines}):\n\n" + "\n".join(result_lines)


        # The working directory may be read-only (as in the Docker image)
        with tempfile.TemporaryDirectory() as directory:
            logs_path = plex.downloadLogs(savepath=directory)
            try:
                with zipfile.ZipFile(logs_path, 'r') as zip_ref:
                    return process_zip(zip_ref)
            except zipfile.BadZipFile:
                return failure("Plex did not return a valid log archive.")
        
    except Exception as e:
        return failure(f"Error getting Plex logs: {str(e)}")

@mcp.tool(annotations=READ_ONLY)
def server_get_info() -> str:
    """Get detailed information about the Plex server.
    
    Returns:
        Dictionary containing server details including version, platform, etc.
    """
    try:
        plex = connect_to_plex()
        server_info = {
            "version": plex.version,
            "platform": plex.platform,
            "platform_version": plex.platformVersion,
            "updated_at": str(plex.updatedAt) if hasattr(plex, 'updatedAt') else None,
            "server_name": plex.friendlyName,
            "machine_identifier": plex.machineIdentifier,
            "my_plex_username": plex.myPlexUsername,
            "my_plex_mapping_state": plex.myPlexMappingState if hasattr(plex, 'myPlexMappingState') else None,
            "certificate": plex.certificate if hasattr(plex, 'certificate') else None,
            "sync": plex.sync if hasattr(plex, 'sync') else None,
            "transcoder_active_video_sessions": plex.transcoderActiveVideoSessions,
            "transcoder_audio": plex.transcoderAudio if hasattr(plex, 'transcoderAudio') else None,
            "transcoder_video_bitrates": plex.transcoderVideoBitrates,
            "transcoder_video_qualities": plex.transcoderVideoQualities,
            "transcoder_video_resolutions": plex.transcoderVideoResolutions,
            "streaming_brain_version": plex.streamingBrainVersion if hasattr(plex, 'streamingBrainVersion') else None,
            "owner_features": plex.ownerFeatures if hasattr(plex, 'ownerFeatures') else None
        }
        
        # Format server information as JSON
        return json.dumps({"status": "success", "data": server_info}, indent=4)
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)}, indent=4)

@mcp.tool(annotations=READ_ONLY)
def server_get_bandwidth(timespan: str = None, lan: str = None) -> str:
    """Get bandwidth statistics from the Plex server.
    
    Args:
        timespan: Time span for bandwidth data (months, weeks, days, hours, seconds)
        lan: Filter by local network (true/false)
    
    Returns:
        Dictionary containing bandwidth statistics
    """
    try:
        kwargs = {}
        if timespan:
            valid_timespans = ['months', 'weeks', 'days', 'hours', 'seconds']
            if timespan.lower() not in valid_timespans:
                return failure(f"Invalid timespan. Choose from: {', '.join(valid_timespans)}")
            kwargs['timespan'] = timespan.lower()
        if lan is not None:
            if lan.lower() not in ('true', 'false'):
                return failure("lan must be true or false")
            kwargs['lan'] = lan.lower() == 'true'
        
        plex = connect_to_plex()
        bandwidth_data = plex.bandwidth(**kwargs)
        
        # Old statistics can refer to accounts and devices that Plex no longer lists
        accounts = {account.id: account for account in plex.systemAccounts()}
        devices = {device.id: device for device in plex.systemDevices()}
        
        bandwidth_stats = []
        for bandwidth in bandwidth_data:
            account = accounts.get(bandwidth.accountID)
            device = devices.get(bandwidth.deviceID)
            bandwidth_stats.append({
                "account": getattr(account, 'name', None),
                "device_id": bandwidth.deviceID,
                "device_name": getattr(device, 'name', None),
                "platform": getattr(device, 'platform', None),
                "client_identifier": getattr(device, 'clientIdentifier', None),
                "at": str(bandwidth.at),
                "bytes": bandwidth.bytes,
                "is_local": bandwidth.lan,
                "timespan (seconds)": bandwidth.timespan
            })
        
        # Format bandwidth information as JSON
        return json.dumps({"status": "success", "data": bandwidth_stats}, indent=4)
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)}, indent=4)

@mcp.tool(annotations=READ_ONLY)
def server_get_current_resources() -> str:
    """Get resource usage information from the Plex server.
    
    Returns:
        Dictionary containing resource usage statistics
    """
    try:
        plex = connect_to_plex()
        
        # Get resource information
        resources_data = []
        
        if hasattr(plex, 'resources'):
            server_resources = plex.resources()
            
            for resource in server_resources:
                # Create an entry for each resource timepoint
                resource_entry = {
                    "timestamp": str(resource.at) if hasattr(resource, 'at') else None,
                    "host_cpu_utilization": resource.hostCpuUtilization if hasattr(resource, 'hostCpuUtilization') else None,
                    "host_memory_utilization": resource.hostMemoryUtilization if hasattr(resource, 'hostMemoryUtilization') else None,
                    "process_cpu_utilization": resource.processCpuUtilization if hasattr(resource, 'processCpuUtilization') else None,
                    "process_memory_utilization": resource.processMemoryUtilization if hasattr(resource, 'processMemoryUtilization') else None,
                    "timespan": resource.timespan if hasattr(resource, 'timespan') else None
                }
                resources_data.append(resource_entry)
        
        # Format resource information as JSON
        return json.dumps({"status": "success", "data": resources_data}, indent=4)
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)}, indent=4)

@mcp.tool(annotations=READ_ONLY)
def server_get_butler_tasks() -> str:
    """Get information about Plex Butler tasks.
    
    Returns:
        Dictionary containing information about scheduled and running butler tasks
    """
    try:
        plex = connect_to_plex()
        
        # Get the base URL and token from the Plex connection
        base_url = plex._baseurl
        token = plex._token
        
        # Make a direct API call to the butler endpoint
        url = f"{base_url}/butler"
        headers = {'X-Plex-Token': token, 'Accept': 'application/xml'}
        
        # Reuse the Plex session so TLS is verified like every other request
        response = plex._session.get(url, headers=headers, timeout=30)
        
        if response.status_code == 200:
            # Parse the XML response
            import xml.etree.ElementTree as ET
            
            try:
                # Try to parse as XML first
                root = ET.fromstring(response.text)
                
                # Extract butler tasks
                butler_tasks = []
                for task_elem in root.findall('.//ButlerTask'):
                    task = {}
                    for attr, value in task_elem.attrib.items():
                        # Convert boolean attributes
                        if value.lower() in ['true', 'false']:
                            task[attr] = value.lower() == 'true'
                        # Convert numeric attributes
                        elif value.isdigit():
                            task[attr] = int(value)
                        else:
                            task[attr] = value
                    butler_tasks.append(task)
                
                # Return the butler tasks directly in the data field
                return json.dumps({"status": "success", "data": butler_tasks}, indent=4)
            except ET.ParseError:
                # Return the raw response if XML parsing fails
                return json.dumps({
                    "status": "error", 
                    "message": "Failed to parse XML response",
                    "raw_response": response.text
                }, indent=4)
        else:
            return json.dumps({
                "status": "error", 
                "message": f"Failed to fetch butler tasks. Status code: {response.status_code}",
                "response": response.text
            }, indent=4)
            
    except Exception as e:
        return json.dumps({
            "status": "error", 
            "message": str(e)
        }, indent=4)

MAX_ALERT_SECONDS = 120
MAX_ALERTS = 500


@mcp.tool(annotations=READ_ONLY)
async def server_get_alerts(timeout: int = 15) -> str:
    """Get real-time alerts from the Plex server by listening on a websocket.
    
    Args:
        timeout: Number of seconds to listen for alerts, from 1 to 120 (default: 15)
    
    Returns:
        Dictionary containing server alerts and their details
    """
    try:
        if not 1 <= timeout <= MAX_ALERT_SECONDS:
            return failure(f"timeout must be between 1 and {MAX_ALERT_SECONDS} seconds")
        plex = await asyncio.to_thread(connect_to_plex)
        
        alerts_data = []
        errors = []
        
        # Called with the notification container, e.g.
        # {"type": "playing", "size": 1, "PlaySessionStateNotification": [...]}
        def alert_callback(data):
            if len(alerts_data) >= MAX_ALERTS:
                return
            alerts_data.append({
                "type": data.get("type", "unknown"),
                "details": {k: v for k, v in data.items() if k not in ("type", "size")}
            })
        
        # Nothing may be printed here: stdout carries the protocol over stdio
        listener = plex.startAlertListener(alert_callback, lambda error: errors.append(str(error)))
        try:
            await asyncio.sleep(timeout)
        finally:
            if listener._ws is not None:
                # Closing waits for the server to answer
                await asyncio.to_thread(listener.stop)
        
        if errors and not alerts_data:
            return json.dumps({"status": "error",
                               "message": redact(f"Alert connection failed: {errors[0]}", plex._token)}, indent=4)
        
        # Format alerts as JSON
        return json.dumps({"status": "success", "data": alerts_data,
                           **({"truncated": True} if len(alerts_data) >= MAX_ALERTS else {})}, indent=4)
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)}, indent=4)

@mcp.tool(annotations=DESTRUCTIVE)
def server_run_butler_task(task_name: str) -> str:
    """Manually run a specific Plex Butler task now.
    
    Args:
        task_name: Name of the butler task to run
    
    Returns:
        Success or error message
    """
    try:
        plex = connect_to_plex()
        
        # Call the runButlerTask method directly on the PlexServer object
        # Valid task names: 'BackupDatabase', 'CheckForUpdates', 'CleanOldBundles', 
        # 'DeepMediaAnalysis', 'GarbageCollection', 'GenerateAutoTags', 
        # 'OptimizeDatabase', 'RefreshLocalMedia', 'RefreshPeriodicMetadata', 
        # 'RefreshLibraries', 'UpgradeMediaAnalysis'
        
        # The name becomes part of the URL, so accept only tasks Plex itself lists
        valid_tasks = [task.name for task in plex.butlerTasks()]
        if task_name not in valid_tasks:
            return json.dumps({
                "status": "error",
                "message": f"Unknown butler task. Valid tasks are: {', '.join(valid_tasks)}"
            }, indent=4)
        
        # Make a direct API call to run the butler task
        base_url = plex._baseurl
        token = plex._token
        
        # Use the correct URL structure: /butler/{taskName}
        url = f"{base_url}/butler/{task_name}"
        headers = {'X-Plex-Token': token}
        
        # Reuse the Plex session so TLS is verified like every other request
        response = plex._session.post(url, headers=headers, timeout=30)
        
        # Add 202 Accepted to the list of successful status codes
        if response.status_code in [200, 201, 202, 204]:
            return json.dumps({"status": "success", "message": f"Butler task '{task_name}' started successfully"}, indent=4)
        else:
            # For error responses, extract the status code and response text in a more readable format
            error_message = f"Failed to run butler task. Status code: {response.status_code}"
            
            # Try to extract a cleaner error message from the HTML response if possible
            if "<html>" in response.text:
                import re
                # Try to extract the status message from an HTML response (like "404 Not Found")
                title_match = re.search(r'<title>(.*?)</title>', response.text)
                if title_match and title_match.group(1):
                    error_message = f"Failed to run butler task: {title_match.group(1)}"
                    
                # Or try to extract from an h1 tag
                h1_match = re.search(r'<h1>(.*?)</h1>', response.text)
                if h1_match and h1_match.group(1):
                    error_message = f"Failed to run butler task: {h1_match.group(1)}"
            
            return json.dumps({
                "status": "error", 
                "message": error_message
            }, indent=4)
            
    except Exception as e:
        return json.dumps({
            "status": "error", 
            "message": str(e)
        }, indent=4)

@mcp.tool(annotations=DESTRUCTIVE)
def server_empty_trash(library_name: str = None) -> str:
    """Empty trash for a specific library or all libraries.
    
    This permanently deletes all items that have been marked for deletion.
    
    Args:
        library_name: Optional name of the library to empty trash for. If not provided, empties trash for all libraries.
    
    Returns:
        Success or error message
    """
    try:
        plex = connect_to_plex()
        
        if library_name is not None:  # An empty name must not mean every library
            target_section, problem = find_section(plex, library_name)
            if problem:
                return problem
            
            # Empty trash for the specific library
            target_section.emptyTrash()
            return json.dumps({
                "status": "success",
                "message": f"Trash emptied for library '{target_section.title}'."
            }, indent=4)
        else:
            # Empty trash for all libraries
            plex.library.emptyTrash()
            return json.dumps({
                "status": "success",
                "message": "Trash emptied for all libraries."
            }, indent=4)
            
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error emptying trash: {str(e)}"
        }, indent=4)

@mcp.tool(annotations=WRITE)
def server_optimize_database() -> str:
    """Optimize the Plex database.
    
    This runs database optimization to improve performance and reduce database size.
    
    Returns:
        Success or error message
    """
    try:
        plex = connect_to_plex()
        
        # Optimize the database
        plex.library.optimize()
        
        return json.dumps({
            "status": "success",
            "message": "Database optimization started. This may take some time to complete."
        }, indent=4)
            
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error optimizing database: {str(e)}"
        }, indent=4)

@mcp.tool(annotations=DESTRUCTIVE)
def server_clean_bundles() -> str:
    """Clean unused media bundles.
    
    This removes unused media bundles (metadata, artwork) that are no longer associated with any media items.
    
    Returns:
        Success or error message
    """
    try:
        plex = connect_to_plex()
        
        # Clean bundles
        plex.library.cleanBundles()
        
        return json.dumps({
            "status": "success",
            "message": "Bundle cleaning started. This removes unused metadata and artwork."
        }, indent=4)
            
    except Exception as e:
        return json.dumps({
            "status": "error",
            "message": f"Error cleaning bundles: {str(e)}"
        }, indent=4)