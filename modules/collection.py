from typing import List, Dict, Any
from modules import mcp, connect_to_plex, DESTRUCTIVE, READ_ONLY, WRITE
from modules import safety
from modules.lookup import failure, find_collection, find_items, find_section, pick_members
import json


def _summary(collection):
    return {
        "title": collection.title,
        "summary": collection.summary,
        "is_smart": collection.smart,
        "ID": collection.ratingKey,
        "items": collection.childCount
    }


@mcp.tool(annotations=READ_ONLY)
def collection_list(library_name: str = None) -> str:
    """List all collections on the Plex server or in a specific library.
    
    Args:
        library_name: Optional name of the library to list collections from
    """
    try:
        plex = connect_to_plex()
        if library_name:
            library, problem = find_section(plex, library_name)
            if problem:
                return problem
            return json.dumps([_summary(c) for c in library.collections()], indent=4)
        
        # No library specified, group the collections of all movie and show libraries
        libraries = {}
        for section in plex.library.sections():
            if section.type in ('movie', 'show'):
                collections = [_summary(c) for c in section.collections()]
                libraries[section.title] = {
                    "type": section.type,
                    "collections_count": len(collections),
                    "collections": collections
                }
        return json.dumps(libraries, indent=4)
    except Exception as e:
        return failure(str(e))


@mcp.tool(annotations=WRITE)
def collection_create(collection_title: str, library_name: str, item_titles: List[str] = None, item_ids: List[int] = None) -> str:
    """Create a new collection with specified items.
    
    Args:
        collection_title: Title for the new collection
        library_name: Name of the library to create the collection in
        item_titles: List of exact media titles to include (optional if item_ids is provided)
        item_ids: List of media IDs to include in the collection (optional if item_titles is provided)
    """
    try:
        if not item_titles and not item_ids:
            return failure("Either item_titles or item_ids must be provided")
        plex = connect_to_plex()
        library, problem = find_section(plex, library_name)
        if problem:
            return problem
        if any(c.title.casefold() == collection_title.casefold() for c in library.collections()):
            return failure(f"Collection '{collection_title}' already exists in library '{library_name}'")
        
        items, unresolved = find_items(plex, [library], item_ids, item_titles)
        if not items:
            return failure("No matching media items found for the collection", **unresolved)
        
        collection = library.createCollection(title=collection_title, items=items)
        return json.dumps({
            "created": True,
            "title": collection.title,
            "id": collection.ratingKey,
            "library": library_name,
            "items_added": len(items),
            **unresolved
        }, indent=4)
    except Exception as e:
        return failure(str(e))


@mcp.tool(annotations=WRITE)
def collection_add_to(collection_title: str = None, collection_id: int = None, library_name: str = None, item_titles: List[str] = None, item_ids: List[int] = None) -> str:
    """Add items to an existing collection.
    
    Args:
        collection_title: Title of the collection to add to (optional if collection_id is provided)
        collection_id: ID of the collection to add to (optional if collection_title is provided)
        library_name: Name of the library containing the collection (required if using collection_title)
        item_titles: List of exact media titles to add (optional if item_ids is provided)
        item_ids: List of media IDs to add to the collection (optional if item_titles is provided)
    """
    try:
        if not item_titles and not item_ids:
            return failure("Either item_titles or item_ids must be provided")
        plex = connect_to_plex()
        collection, problem = find_collection(plex, collection_id, collection_title, library_name)
        if problem:
            return problem
        
        sections = [collection.section()] if item_titles else []
        items, unresolved = find_items(plex, sections, item_ids, item_titles)
        if not items:
            return failure("No matching media items found to add to the collection", **unresolved)
        
        current = {item.ratingKey for item in collection.items()}
        new_items = [item for item in items if item.ratingKey not in current]
        if new_items:
            collection.addItems(new_items)
        
        return json.dumps({
            "added": bool(new_items),
            "title": collection.title,
            "items_added": [item.title for item in new_items],
            "items_already_in_collection": [item.title for item in items if item.ratingKey in current],
            **unresolved,
            "total_items": len(current) + len({item.ratingKey for item in new_items})
        }, indent=4)
    except Exception as e:
        return failure(str(e))


@mcp.tool(annotations=DESTRUCTIVE)
def collection_remove_from(collection_title: str = None, collection_id: int = None, library_name: str = None, item_titles: List[str] = None, item_ids: List[int] = None) -> str:
    """Remove items from a collection.
    
    Args:
        collection_title: Title of the collection to remove from (optional if collection_id is provided)
        collection_id: ID of the collection to remove from (optional if collection_title is provided)
        library_name: Name of the library containing the collection (required if using collection_title)
        item_titles: List of media titles to remove from the collection
        item_ids: List of media IDs to remove; use it when several items share a title
    """
    try:
        if not item_titles and not item_ids:
            return failure("Either item_titles or item_ids must be provided")
        plex = connect_to_plex()
        collection, problem = find_collection(plex, collection_id, collection_title, library_name)
        if problem:
            return problem
        
        current = collection.items()
        items, missing, problem = pick_members(current, item_ids, item_titles)
        if problem:
            return problem
        if not items:
            return failure("No matching items found in the collection to remove",
                           collection_title=collection.title, collection_id=collection.ratingKey,
                           current_items=[{"title": i.title, "type": i.type, "id": i.ratingKey} for i in current])
        
        collection.removeItems(items)
        return json.dumps({
            "removed": True,
            "title": collection.title,
            "items_removed": [item.title for item in items],
            "items_not_found": missing,
            "remaining_items": len(current) - len({item.ratingKey for item in items})
        }, indent=4)
    except Exception as e:
        return failure(str(e))


@mcp.tool(annotations=DESTRUCTIVE)
def collection_delete(collection_title: str = None, collection_id: int = None, library_name: str = None) -> str:
    """Delete a collection. The media it contains is kept.
    
    Args:
        collection_title: Title of the collection to delete (optional if collection_id is provided)
        collection_id: ID of the collection to delete (optional if collection_title is provided)
        library_name: Name of the library containing the collection (required if using collection_title)
    """
    try:
        plex = connect_to_plex()
        collection, problem = find_collection(plex, collection_id, collection_title, library_name)
        if problem:
            return problem
        title = collection.title
        collection.delete()
        return json.dumps({"deleted": True, "title": title}, indent=4)
    except Exception as e:
        return failure(str(e))


@mcp.tool(annotations=DESTRUCTIVE)
def collection_edit(collection_title: str = None, collection_id: int = None, library_name: str = None, 
                      new_title: str = None, new_sort_title: str = None,
                      new_summary: str = None, new_content_rating: str = None,
                      new_labels: List[str] = None, add_labels: List[str] = None,
                      remove_labels: List[str] = None,
                      poster_path: str = None, poster_url: str = None,
                      background_path: str = None, background_url: str = None,
                      new_advanced_settings: Dict[str, Any] = None) -> str:
    """Comprehensively edit a collection's attributes.
    
    Args:
        collection_title: Title of the collection to edit (optional if collection_id is provided)
        collection_id: ID of the collection to edit (optional if collection_title is provided)
        library_name: Name of the library containing the collection (required if using collection_title)
        new_title: New title for the collection
        new_sort_title: New sort title for the collection
        new_summary: New summary/description for the collection
        new_content_rating: New content rating (e.g., PG-13, R, etc.)
        new_labels: Set completely new labels (replaces existing)
        add_labels: Labels to add to existing ones
        remove_labels: Labels to remove from existing ones
        poster_path: Path to a new poster image file
        poster_url: URL to a new poster image
        background_path: Path to a new background/art image file
        background_url: URL to a new background/art image
        new_advanced_settings: Plex preference IDs and values, e.g. {"collectionMode": 2, "collectionSort": 1}
    """
    try:
        plex = connect_to_plex()
        
        collection, problem = find_collection(plex, collection_id, collection_title, library_name)
        if problem:
            return problem
        
        # Reject unsafe artwork before changing anything
        if poster_path:
            poster_path = safety.image_file(poster_path)
        elif poster_url:
            safety.image_url(poster_url)
        if background_path:
            background_path = safety.image_file(background_path)
        elif background_url:
            safety.image_url(background_url)
        
        # Track changes
        changes = []
        
        # Edit basic attributes
        edits = []
        
        if new_title is not None and new_title != collection.title:
            edits.append((collection.editTitle, new_title))
            changes.append(f"title to '{new_title}'")
        
        if new_sort_title is not None:
            current_sort = getattr(collection, 'titleSort', '')
            if new_sort_title != current_sort:
                edits.append((collection.editSortTitle, new_sort_title))
                changes.append(f"sort title to '{new_sort_title}'")
        
        if new_summary is not None:
            current_summary = getattr(collection, 'summary', '')
            if new_summary != current_summary:
                edits.append((collection.editSummary, new_summary))
                changes.append("summary")
        
        if new_content_rating is not None:
            current_rating = getattr(collection, 'contentRating', '')
            if new_content_rating != current_rating:
                edits.append((collection.editContentRating, new_content_rating))
                changes.append(f"content rating to '{new_content_rating}'")
        
        # Send the basic edits together. These methods use the field names Plex expects
        # ("title.value"); edit(title=...) would be accepted but have no effect.
        if edits:
            collection.batchEdits()
            for edit_field, value in edits:
                edit_field(value)
            collection.saveEdits()
        
        # Handle labels
        current_labels = {label.tag.casefold(): label.tag for label in getattr(collection, 'labels', [])}
        
        if new_labels is not None:
            # Replace all labels
            wanted = {label.casefold() for label in new_labels}
            to_remove = [tag for key, tag in current_labels.items() if key not in wanted]
            to_add = [label for label in new_labels if label.casefold() not in current_labels]
        else:
            to_remove = [current_labels[label.casefold()] for label in remove_labels or []
                         if label.casefold() in current_labels]
            to_add = [label for label in add_labels or [] if label.casefold() not in current_labels]
        
        if to_remove:
            collection.removeLabel(to_remove)
            changes.append(f"removed labels: {', '.join(to_remove)}")
        if to_add:
            if to_remove:
                # addLabel resends the labels it has loaded, which would restore the removed ones
                collection.reload()
            collection.addLabel(to_add)
            changes.append(f"added labels: {', '.join(to_add)}")
        
        # Handle artwork
        if poster_path:
            collection.uploadPoster(filepath=poster_path)
            changes.append("poster (from file)")
        elif poster_url:
            collection.uploadPoster(url=poster_url)
            changes.append("poster (from URL)")
        
        if background_path:
            collection.uploadArt(filepath=background_path)
            changes.append("background art (from file)")
        elif background_url:
            collection.uploadArt(url=background_url)
            changes.append("background art (from URL)")
        
        # Handle advanced settings
        if new_advanced_settings:
            try:
                collection.editAdvanced(**new_advanced_settings)
                changes.extend(f"advanced setting '{key}'" for key in new_advanced_settings)
            except Exception as setting_error:
                return json.dumps({
                    "status": "error", "message": f"Error setting advanced settings: {str(setting_error)}",
                    "changes_already_made": changes
                }, indent=4)
        
        if not changes:
            return json.dumps({"updated": False, "message": "No changes made to the collection"}, indent=4)
        
        # Get the collection title for the response (use new_title if it was changed)
        collection_title_to_return = new_title if new_title else collection.title
        
        return json.dumps({
            "updated": True,
            "title": collection_title_to_return,
            "changes": changes
        }, indent=4)
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)}, indent=4)
