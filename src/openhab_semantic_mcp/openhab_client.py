"""openHAB REST API client with SSE support.

This module provides a client for interacting with openHAB's REST API,
including fetching semantic items and listening for real-time state updates
via Server-Sent Events (SSE).
"""

import json
import logging
import threading
import time
from typing import Callable, Iterable, List, Optional, Set

import requests
import sseclient

from .dto import Equipment, Item, Location, State
from .exceptions import (
    OpenHABConnectionError,
    OpenHABTimeoutError,
    OpenHABAuthenticationError,
    ItemNotFoundError,
    ItemCommandError,
    ItemStateError,
)

# Get logger for this module
logger = logging.getLogger(__name__)


class OpenHAB:
    """openHAB REST API client with authentication and SSE support."""

    def __init__(
        self,
        base_url: str,
        api_token: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        read_only_items: Optional[Iterable[str]] = None,
        hidden_items: Optional[Iterable[str]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        # Access control, configured on the server side only (not via openHAB
        # data), so that clients of this server cannot lift the restriction.
        self.read_only_items = frozenset(read_only_items or ())
        self.hidden_items = frozenset(hidden_items or ())
        self.session = requests.Session()

        # Set up authentication
        if api_token:
            self.session.headers.update({"X-OPENHAB-TOKEN": api_token})
        elif username and password:
            self.session.auth = (username, password)

        # SSE related attributes
        self._sse_thread = None
        self._sse_running = False
        self._sse_stop_event = threading.Event()
        self._sse_callback = None
        self._item_names = None
        self._channel_id = None

    def get_semantic_points(self) -> List[Item]:
        """Fetch all semantic points from openHAB.

        Returns:
            List of Item objects representing semantic points with their metadata
        """

        response = self.session.get(f"{self.base_url}/rest/items?parents=true")
        response.raise_for_status()

        # Process the response
        response_json = response.json()
        processed_items = []

        for item in response_json:
            # Check if item has semantics metadata with Point_* value
            semantics = item.get("metadata", {}).get("semantics", {})
            semantics_value = semantics.get("value", "")

            if semantics_value.startswith("Point_"):
                # Server-side access control: the item itself or any of its
                # (nested) parent groups may be listed as hidden or read-only.
                names = self._item_and_ancestor_names(item)
                if names & self.hidden_items:
                    logger.debug("Skipping %s: hidden by configuration", item["name"])
                    continue
                protected = bool(names & self.read_only_items)

                # Extract semantic information
                config = semantics.get("config", {})

                equipment_name = config.get("isPointOf")

                location_obj = None

                # Check if item has hasLocation in its own semantics
                location_name = config.get("hasLocation")
                if location_name:
                    location_item = self._find_parent_by_name(
                        item.get("parents", []), location_name
                    )
                    if location_item:
                        location_obj = self._build_location_hierarchy(location_item)
                # Check for the equipment location instead (recursive)
                elif equipment_name:
                    equipment_item = self._find_parent_by_name(
                        item.get("parents", []), equipment_name
                    )
                    if equipment_item:
                        location_obj = self._find_equipment_location_recursive(
                            equipment_item, item.get("parents", [])
                        )

                equipment = None
                if equipment_name:
                    equipment_item = self._find_parent_by_name(
                        item.get("parents", []), equipment_name
                    )
                    if equipment_item:
                        equipment = self._build_equipment_hierarchy(equipment_item)

                # Extract read_only from stateDescription, defaulting to False
                state_description = item.get("stateDescription", {})
                read_only = state_description.get("readOnly", False)
                if protected:
                    read_only = True

                # Extract allowed_commands from commandDescription
                command_description = item.get("commandDescription", {})
                command_options = command_description.get("commandOptions", [])
                allowed_commands = [
                    cmd.get("command") for cmd in command_options if cmd.get("command")
                ]
                command_labels = {
                    cmd["command"]: cmd["label"]
                    for cmd in command_options
                    if cmd.get("command") and cmd.get("label")
                } or None

                # Extract allowed_states from stateDescription
                state_description = item.get("stateDescription", {})
                state_options = state_description.get("options", [])
                allowed_states = [
                    opt.get("value") for opt in state_options if opt.get("value")
                ]
                state_labels = {
                    opt["value"]: opt["label"]
                    for opt in state_options
                    if opt.get("value") and opt.get("label")
                } or None

                # Create Item object with all properties
                semantic_point = semantics_value.replace("Point_", "")
                semantic_property = config.get("relatesTo")
                if semantic_property:
                    semantic_property = semantic_property.replace("Property_", "")

                processed_items.append(
                    Item(
                        name=item["name"],
                        label=item.get("label"),
                        type=item["type"],
                        state=State(value=item["state"]) if item.get("state") else None,
                        location=location_obj,
                        equipment=equipment,
                        point=semantic_point if semantic_point.strip() else None,
                        property=(
                            semantic_property
                            if semantic_property and semantic_property.strip()
                            else None
                        ),
                        read_only=read_only,
                        allowed_commands=allowed_commands if allowed_commands else None,
                        allowed_states=allowed_states if allowed_states else None,
                        command_labels=command_labels,
                        state_labels=state_labels,
                    )
                )

        return processed_items

    @staticmethod
    def _item_and_ancestor_names(item: dict) -> Set[str]:
        """Return the item's name plus the names of all its (nested) parent groups."""
        names = {item.get("name")}
        stack = list(item.get("parents") or [])
        while stack:
            parent = stack.pop()
            name = parent.get("name")
            if name in names:
                continue
            names.add(name)
            stack.extend(parent.get("parents") or [])
        names.discard(None)
        return names

    def _build_recursive_locations(self, location_obj: Optional[Location]) -> List[str]:
        """Build recursive list of location names from root to current location"""
        locations = []
        current = location_obj

        while current:
            locations.append(current.name)
            current = current.parent

        return list(reversed(locations))  # Root to current

    def _find_parent_by_name(
        self, parents: List[dict], target_name: str
    ) -> Optional[dict]:
        """Find a parent item by name in the parents list."""
        return next(
            (parent for parent in parents if parent.get("name") == target_name), None
        )

    def _find_equipment_location_recursive(
        self, equipment_item: dict, all_parents: List[dict]
    ) -> Optional[Location]:
        """Recursively find location for equipment by traversing parent hierarchy.

        Args:
            equipment_item: Current equipment item to check
            all_parents: All parents from the original item for searching

        Returns:
            Location object if found, None otherwise
        """
        if not equipment_item:
            return None

        # Check if current equipment has location
        equipment_semantics = equipment_item.get("metadata", {}).get("semantics", {})
        location_name = equipment_semantics.get("config", {}).get("hasLocation")

        if location_name:
            # Find location item in the equipment's parents
            location_item = self._find_parent_by_name(
                equipment_item.get("parents", []), location_name
            )
            if location_item:
                location_obj = self._build_location_hierarchy(location_item)
                return location_obj

        # Check if current equipment has parent equipment (isPartOf)
        parent_equipment_name = equipment_semantics.get("config", {}).get("isPartOf")
        if parent_equipment_name:
            # Find parent equipment in the equipment's parents
            parent_equipment_item = self._find_parent_by_name(
                equipment_item.get("parents", []), parent_equipment_name
            )
            if parent_equipment_item:
                # Recursively search in parent equipment
                return self._find_equipment_location_recursive(
                    parent_equipment_item, all_parents
                )

        return None

    def _build_equipment_hierarchy(self, equipment_item: dict) -> Equipment:
        """Recursively build Equipment objects with parent relationships using semantic labels."""
        # Extract semantic information
        semantics = equipment_item.get("metadata", {}).get("semantics", {})
        semantics_value = semantics.get("value", "")
        equipment_name = equipment_item.get("name")

        # Get equipment type (remove "Equipment_" prefix)
        equipment_type = (
            semantics_value.replace("Equipment_", "") if semantics_value else ""
        )
        equipment_hierarchy = equipment_type.split("_")
        equipment_full = "_".join(equipment_hierarchy)  # Full hierarchy for indexing
        equipment_short_name = equipment_hierarchy[-1]  # Just "Downlight" for LLM

        # Check for parent equipment via isPartOf relationship
        parent_equipment = None
        config = semantics.get("config", {})
        parent_equipment_name = config.get("isPartOf")

        if parent_equipment_name:
            parent_equipment_item = self._find_parent_by_name(
                equipment_item.get("parents", []), parent_equipment_name
            )
            if parent_equipment_item:
                parent_equipment = self._build_equipment_hierarchy(
                    parent_equipment_item
                )

        # Create equipment object with short name
        equipment = Equipment(
            type=equipment_full,  # Use full hierarchy for type
            id=equipment_name,
            label=equipment_item.get("label"),
            parent=parent_equipment,
            short_name=equipment_short_name,  # LLM-friendly name
        )

        return equipment

    def _build_location_hierarchy(self, location_item: dict) -> Location:
        """Recursively build Location objects with parent relationships using semantic labels."""
        # Extract semantic information
        semantics = location_item.get("metadata", {}).get("semantics", {})
        semantics_value = semantics.get("value", "")

        # All openHAB locations should have semantic tags starting with "Location_"
        if not semantics_value.startswith("Location_"):
            raise ValueError(
                f"Invalid location semantics: {semantics_value}. Expected 'Location_*'"
            )

        # Extract location hierarchy from semantic value: Location_Indoor_Room_LivingRoom
        location_hierarchy = semantics_value.replace("Location_", "").split("_")
        location_full = "_".join(location_hierarchy)  # Keep full hierarchy for indexing
        location_name = location_hierarchy[-1]  # Just "LivingRoom" for LLM

        # Create the current location with short name
        current_location = Location(
            name=location_full,  # Use full semantic hierarchy as name
            short_name=location_name,  # LLM-friendly name
            label=location_item.get("label"),
        )

        # Check if this location has a parent (isPartOf in semantics)
        location_config = semantics.get("config", {})
        parent_name = location_config.get("isPartOf")

        if parent_name:
            # Find the parent location item in location's own parents
            parent_item = self._find_parent_by_name(
                location_item.get("parents", []), parent_name
            )
            if parent_item:
                # Recursively build parent hierarchy
                parent_location = self._build_location_hierarchy(parent_item)
                current_location.parent = parent_location

        # Return location with short name
        return current_location

    @property
    def sse_running(self) -> bool:
        """Whether the SSE listener has been started."""
        return self._sse_running

    def start_sse_listener(
        self,
        callback: Callable[[str, State], None] = None,
        item_names: List[str] = None,
    ):
        """Start Server-Sent Events listener for real-time state updates.

        Args:
            callback: Function to call when state updates occur
            item_names: List of item names to monitor
        """
        if self._sse_running:
            logger.warning("SSE listener is already running")
            return

        self._sse_running = True
        self._sse_stop_event.clear()
        self._item_names = item_names  # Store item names for channel configuration
        self._sse_callback = callback

        # Start SSE worker thread
        self._sse_thread = threading.Thread(target=self._sse_worker, daemon=True)
        self._sse_thread.start()
        logger.info("SSE listener started")

    def _sse_worker(self):
        """Worker function for SSE listening"""

        while not self._sse_stop_event.is_set():
            self._channel_id = None

            try:
                logger.info("Connecting to SSE stream...")
                response = self.session.get(
                    f"{self.base_url}/rest/events/states",
                    headers={"accept": "*/*"},
                    stream=True,
                    timeout=30,
                )
                response.raise_for_status()

                logger.info("Connected to SSE stream, waiting for channel ID...")

                for event in sseclient.SSEClient(response).events():
                    if self._sse_stop_event.is_set():
                        break

                    if hasattr(event, "event") and hasattr(event, "data"):
                        event_type = event.event
                        event_data = event.data

                        if not self._channel_id and event_type == "ready":
                            self._channel_id = event_data
                            logger.info("Got SSE channel ID: %s", self._channel_id)
                            self.update_sse_items(self._item_names)
                            continue

                        if event_data and event_type == "message":
                            try:
                                parsed_data = json.loads(event_data)
                                for item_name, item_data in parsed_data.items():
                                    state_obj = State(
                                        value=item_data.get("state"),
                                        display_state=item_data.get("displayState"),
                                        state_type=item_data.get("type"),
                                        numeric_state=item_data.get("numericState"),
                                        unit=item_data.get("unit"),
                                    )
                                    if self._sse_callback:
                                        self._sse_callback(item_name, state_obj)
                            except Exception as e:
                                logger.error("Error processing event data: %s", e)

            except Exception as e:
                logger.error("SSE connection error: %s", e)
                if not self._sse_stop_event.is_set():
                    logger.info("Reconnecting in 5 seconds...")
                    time.sleep(5)
                else:
                    break

    def update_sse_items(self, item_names: List[str]):
        """Update items for existing SSE channel

        Args:
            item_names: List of item names to filter for

        Returns:
            bool: True if update was successful, False otherwise
        """
        # Remember the items even without an active channel: the SSE worker
        # subscribes them when it (re)connects
        self._item_names = item_names

        if not hasattr(self, "_channel_id") or not self._channel_id:
            logger.warning("No active SSE channel - call start_sse_listener first")
            return False

        logger.info("Updating SSE channel with %s items", len(item_names))
        channel_url = f"{self.base_url}/rest/events/states/{self._channel_id}"
        items_json = json.dumps(item_names)

        try:
            post_response = self.session.post(
                channel_url,
                data=items_json,
                headers={"Content-Type": "application/json"},
            )
            post_response.raise_for_status()
            logger.info(
                "Successfully updated SSE channel with %s items", len(item_names)
            )
            return True
        except Exception as e:
            logger.error("Failed to update SSE channel: %s", e)
            return False

    def stop_sse_listener(self):
        """Stop the SSE listener"""
        if not self._sse_running:
            logger.info("SSE listener is not running")
            return

        self._sse_running = False
        self._sse_stop_event.set()

        if self._sse_thread and self._sse_thread.is_alive():
            self._sse_thread.join(timeout=5)

        logger.info("SSE listener stopped")

    def send_command(self, item_name: str, command: str) -> dict:
        """Send a command to an openHAB item

        Args:
            item_name: Name of the item to command
            command: Command to send

        Returns:
            dict: Result with success status and optional error details
        """
        try:
            url = f"{self.base_url}/rest/items/{item_name}"
            response = self.session.post(
                url,
                data=command,
                headers={
                    "Content-Type": "text/plain",
                    "X-OpenHAB-Source": "openhab-semantic-mcp",
                },
            )
            response.raise_for_status()

            logger.info(
                "Command sent successfully to item '%s': %s", item_name, command
            )
            return {"success": True}

        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                raise ItemNotFoundError(item_name)
            elif e.response.status_code == 401:
                raise OpenHABAuthenticationError(
                    "Authentication failed", "token_or_basic"
                ) from e
            elif e.response.status_code == 403:
                raise ItemCommandError(
                    item_name, command, f"Permission denied for item '{item_name}'"
                ) from e
            else:
                error_msg = f"HTTP {e.response.status_code}: {e.response.reason}"
                raise ItemCommandError(item_name, command, error_msg) from e

        except requests.exceptions.Timeout as e:
            raise OpenHABTimeoutError(
                f"Command timeout for item '{item_name}'", timeout_seconds=30
            ) from e

        except requests.exceptions.ConnectionError as e:
            raise OpenHABConnectionError(
                f"Failed to connect to OpenHAB at {self.base_url}", url=self.base_url
            ) from e

        except Exception as e:
            raise ItemCommandError(item_name, command, str(e)) from e

    def get_persistence(self, item_name: str, start_utc: str, end_utc: str) -> dict:
        """Read persisted states of an item from the default persistence service.

        Works for past values and for forecast time series stored with future
        timestamps.

        Args:
            item_name: Name of the item
            start_utc: Start time, format yyyy-MM-ddTHH:mm:ss.SSSZ (UTC)
            end_utc: End time, same format

        Returns:
            dict: openHAB response ({"name", "datapoints", "unit"?, "data": [{"time": ms, "state": str}]})
        """
        try:
            response = self.session.get(
                f"{self.base_url}/rest/persistence/items/{item_name}",
                params={"starttime": start_utc, "endtime": end_utc},
                timeout=30,
            )
            response.raise_for_status()
            return response.json()
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                raise ItemNotFoundError(item_name) from e
            if e.response is not None and e.response.status_code == 401:
                raise OpenHABAuthenticationError(
                    "Authentication failed", "token_or_basic"
                ) from e
            raise
        except requests.exceptions.Timeout as e:
            raise OpenHABTimeoutError(
                f"Persistence query timeout for item '{item_name}'", timeout_seconds=30
            ) from e
        except requests.exceptions.ConnectionError as e:
            raise OpenHABConnectionError(
                f"Failed to connect to OpenHAB at {self.base_url}", url=self.base_url
            ) from e

    def post_update(self, item_name: str, state: str) -> dict:
        """Post a state update to an openHAB item

        Args:
            item_name: Name of the item to update
            state: New state value

        Returns:
            dict: Result with success status and optional error details
        """
        try:
            url = f"{self.base_url}/rest/items/{item_name}/state"
            response = self.session.put(
                url,
                data=state,
                headers={
                    "Content-Type": "text/plain",
                    "X-OpenHAB-Source": "openhab-semantic-mcp",
                },
            )
            response.raise_for_status()
            logger.info(
                "Successfully updated state '%s' for item '%s' via MCP",
                state,
                item_name,
            )
            return {"success": True}
        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                raise ItemNotFoundError(item_name) from e
            elif e.response.status_code == 401:
                raise OpenHABAuthenticationError(
                    "Authentication failed", "token_or_basic"
                ) from e
            elif e.response.status_code == 403:
                raise ItemStateError(
                    item_name, state, f"Permission denied for item '{item_name}'"
                ) from e
            else:
                error_msg = f"HTTP {e.response.status_code}: {e.response.reason}"
                raise ItemStateError(item_name, state, error_msg) from e
        except requests.exceptions.Timeout:
            raise OpenHABTimeoutError(
                f"State update timeout for item '{item_name}'", timeout_seconds=30
            ) from e
        except requests.exceptions.ConnectionError:
            raise OpenHABConnectionError(
                f"Failed to connect to OpenHAB at {self.base_url}", url=self.base_url
            ) from e
        except Exception as e:
            raise ItemStateError(item_name, state, str(e)) from e

    def close(self):
        """Close the HTTP session."""
        if hasattr(self, "session") and self.session:
            self.session.close()

    def __del__(self):
        """Cleanup on garbage collection."""
        try:
            self.close()
        except Exception:
            pass
