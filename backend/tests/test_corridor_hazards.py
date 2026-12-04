"""
Corridors, halls and stairwells have sensors but are not graph nodes: a graph
edge runs THROUGH them. Each edge lists those rooms in `via_rooms`, and a
hazard in any of them must block the edge (and trigger re-routing), exactly as
a hazard in a room node does.

Runs against the real demo hospital (shared-contracts) in its own schema.
"""
import pytest

from database import demo_data
from database.connection import DatabaseUnavailableError, db_manager
from database.migrations.migrate import MigrationRunner
from database.seed import demo_building, seed_building
from events.event_bus import Event, event_bus
from pathfinding.graph_loader import GraphLoader
from pathfinding.route_calculator import RouteCalculator
from pathfinding.route_monitor import RouteMonitor

SCHEMA = "pyronav_test_corridors"


@pytest.fixture
def hospital():
    saved = db_manager.current_config()
    db_manager.configure(search_path=SCHEMA)
    try:
        db_manager.execute_write(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    except DatabaseUnavailableError as exc:
        db_manager.configure(**saved)
        pytest.skip(f"PostgreSQL not reachable ({exc}) - database tests skipped")
    db_manager.execute_write(f"CREATE SCHEMA {SCHEMA}")
    try:
        with db_manager.get_connection() as conn:
            MigrationRunner(conn).run()
        seed_building(demo_building(), replace=True)
        db_manager.execute_write("UPDATE rooms SET current_hazard_level = 'NORMAL'")
        yield db_manager
    finally:
        db_manager.execute_write(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        db_manager.configure(**saved)


def _set_level(db, room_id, level):
    db.execute_write("UPDATE rooms SET current_hazard_level = %s WHERE room_id = %s", (level, room_id))


def test_every_sensor_room_is_a_node_or_on_an_edge():
    """A room with sensors that no route can pass through would be ignored by routing."""
    node_rooms = {n.get("room_id") for n in demo_data.graph_nodes()}
    via_rooms = {r for e in demo_data.graph_edges() for r in e.get("via_rooms", [])}
    sensor_rooms = {s["room_id"] for s in demo_data.sensors()}
    known_rooms = {r["room_id"] for r in demo_data.rooms()}

    assert via_rooms <= known_rooms, f"unknown via_rooms: {via_rooms - known_rooms}"
    assert sensor_rooms - node_rooms - via_rooms == set()


@pytest.mark.database
def test_via_rooms_are_loaded_with_the_graph(hospital):
    graph = GraphLoader(hospital).load_graph()
    edge = next(e for e in graph["edges"]["icu"] if e["to"] == "isolation_room")
    assert edge["via_rooms"] == ["corridor_north"]
    # both directions of a bidirectional edge carry it
    back = next(e for e in graph["edges"]["isolation_room"] if e["to"] == "icu")
    assert back["via_rooms"] == ["corridor_north"]


@pytest.mark.database
def test_hazard_in_corridor_blocks_routes_through_it(hospital):
    calc = RouteCalculator(hospital)
    before = calc.calculate_route("radiology")
    assert before["status"] == "ROUTE_FOUND"

    _set_level(hospital, "corridor_west", "CRITICAL")
    after = RouteCalculator(hospital).calculate_route("radiology")

    # radiology only opens onto the west corridor
    assert after["status"] == "NO_VALID_ROUTE"
    assert "corridor_west" in after["hazard_state_snapshot"]


@pytest.mark.database
def test_corridor_hazard_reroutes_around_it(hospital):
    _set_level(hospital, "corridor_east", "HIGH_RISK")
    route = RouteCalculator(hospital).calculate_route("operation_theater")

    assert route["status"] == "ROUTE_FOUND"
    graph = GraphLoader(hospital).load_graph()
    used_via = {
        room
        for a, b in zip(route["node_ids"], route["node_ids"][1:])
        for e in graph["edges"][a] if e["to"] == b
        for room in e.get("via_rooms", [])
    }
    assert "corridor_east" not in used_via


@pytest.mark.database
def test_monitor_recalculates_when_a_corridor_on_the_route_ignites(hospital):
    monitor = RouteMonitor(hospital)
    published = []
    event_bus.subscribe("route_updated", published.append)
    try:
        monitor.set_route(monitor.calculator.calculate_route("icu"))
        assert monitor.current_route["status"] == "ROUTE_FOUND"

        _set_level(hospital, "corridor_north", "CRITICAL")
        monitor.on_room_hazard_changed(Event(event_type="room_status_changed",
                                             data={"room_id": "corridor_north", "hazard_level": "CRITICAL"}))
    finally:
        event_bus.unsubscribe("route_updated", published.append)
        event_bus.unsubscribe("room_status_changed", monitor.on_room_hazard_changed)

    assert published, "a hazard in a corridor on the route must trigger re-routing"
    assert published[-1].data["status"] == "NO_VALID_ROUTE"  # every ICU door opens onto it


@pytest.mark.database
def test_monitor_recovers_a_route_when_the_hazard_clears(hospital):
    monitor = RouteMonitor(hospital)
    published = []
    event_bus.subscribe("route_updated", published.append)
    try:
        _set_level(hospital, "corridor_north", "CRITICAL")
        monitor.set_route(monitor.calculator.calculate_route("icu", algorithm="bfs"))
        assert monitor.current_route["status"] == "NO_VALID_ROUTE"

        _set_level(hospital, "corridor_north", "NORMAL")
        monitor.on_room_hazard_changed(Event(event_type="room_status_changed",
                                             data={"room_id": "corridor_north", "hazard_level": "NORMAL"}))
    finally:
        event_bus.unsubscribe("route_updated", published.append)
        event_bus.unsubscribe("room_status_changed", monitor.on_room_hazard_changed)

    assert published and published[-1].data["status"] == "ROUTE_FOUND"
    assert published[-1].data["algorithm"] == "bfs"  # keeps the operator's algorithm


@pytest.mark.database
@pytest.mark.parametrize("origin, first_steps", [
    ("corridor_west", {"pharmacy", "radiology", "lab", "cafeteria", "J_BOT_LC"}),
    ("hall_southwest", {"J_BOT_LC", "main_lobby"}),
    ("stair_sw", {"J_BOT_LC", "EXIT-SW", "cafeteria"}),
])
def test_route_can_start_in_a_corridor_hall_or_stairwell(hospital, origin, first_steps):
    route = RouteCalculator(hospital).calculate_route(origin)

    assert route["status"] == "ROUTE_FOUND"
    assert route["node_ids"][0] == origin
    assert route["node_ids"][1] in first_steps
    assert route["node_ids"][-1].startswith("EXIT-")
    assert len(route["edge_ids"]) == len(route["node_ids"]) - 2  # the first leg is not a graph edge


@pytest.mark.database
def test_person_in_a_burning_corridor_is_still_led_out(hospital):
    _set_level(hospital, "corridor_south", "CRITICAL")
    route = RouteCalculator(hospital).calculate_route("corridor_south")

    assert route["status"] == "ROUTE_FOUND"
    assert route["node_ids"][-1].startswith("EXIT-")
