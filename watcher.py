import time
import os
import sys
import subprocess
import argparse
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

# Default paths and configuration
SERVER_PATH = os.getcwd()  # Current working directory
MODULES_PATH = os.path.join(SERVER_PATH, "modules")  # Modules subdirectory
SERVER_MODULE = "plex_mcp_server"  # Correct module name

class MCPServerHandler(FileSystemEventHandler):
    def __init__(self, transport=None, host=None, port=None):
        self.process = None
        self.transport = transport
        self.host = host
        self.port = port
        self.start_server()
    
    def stop_server(self):
        if self.process is None or self.process.poll() is not None:
            return
        print("Stopping server...")
        self.process.terminate()
        try:
            self.process.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            print("Server still running, killing forcefully...")
            self.process.kill()
            self.process.wait()
    
    def start_server(self):
        self.stop_server()
        
        command = [sys.executable, "-m", SERVER_MODULE]
        
        # Add command line arguments if provided
        if self.transport:
            command.extend(["--transport", self.transport])
        if self.host:
            command.extend(["--host", self.host])
        if self.port:
            command.extend(["--port", str(self.port)])
        
        print(f"Starting server with command: {' '.join(command)}")
        # In its own process group, so that Ctrl+C reaches only the watcher
        if sys.platform == 'win32':
            options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        else:
            options = {"start_new_session": True}
        self.process = subprocess.Popen(command, cwd=SERVER_PATH, **options)
    
    def on_modified(self, event):
        if event.src_path.endswith('.py'):
            print(f"Change detected in {event.src_path}")
            self.start_server()

if __name__ == "__main__":
    # Parse command line arguments
    parser = argparse.ArgumentParser(description="Watch for changes in MCP server files and restart the server")
    parser.add_argument("--transport", help="Transport type (e.g., http, websocket)")
    parser.add_argument("--host", help="Host address to bind to")
    parser.add_argument("--port", help="Port to bind to")
    args = parser.parse_args()
    
    # Create event handler with provided arguments
    event_handler = MCPServerHandler(
        transport=args.transport,
        host=args.host,
        port=args.port
    )
    
    # Set up observers for both main directory and modules subdirectory
    observer = Observer()
    observer.schedule(event_handler, SERVER_PATH, recursive=False)
    
    # Make sure modules directory exists before watching it
    if os.path.exists(MODULES_PATH) and os.path.isdir(MODULES_PATH):
        observer.schedule(event_handler, MODULES_PATH, recursive=True)
    else:
        print(f"Warning: Modules directory {MODULES_PATH} not found, only watching main directory")
    
    observer.start()
    
    print(f"Watching for changes in {SERVER_PATH} and {MODULES_PATH} (if exists)")
    
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("Stopping watcher...")
        observer.stop()
        event_handler.stop_server()
    observer.join()
