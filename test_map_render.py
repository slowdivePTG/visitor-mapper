import json

import numpy as np

from map_render import _get_land_skeleton, generate_globe_map
from generate_archival_map import print_country_visits, print_quarantine_counts


def _point_cloud(records):
    html = generate_globe_map(records, show_current=False)
    payload = html.split("var pointCloud = ", 1)[1].split(";\nvar currentData =", 1)[0]
    return json.loads(payload)


def _land_index(lat, lon):
    _, _, tree = _get_land_skeleton()
    lat_r = np.radians(lat)
    lon_r = np.radians(lon)
    _, idx = tree.query([
        np.cos(lat_r) * np.cos(lon_r),
        np.sin(lat_r),
        np.cos(lat_r) * np.sin(lon_r),
    ])
    return int(idx)


def _city_counts(point):
    return {city["name"]: city["count"] for city in point["cities"]}


def test_same_named_cities_in_different_places_stay_separate():
    ca_lat, ca_lon = 34.1626, -118.1273
    ca_other_lat, ca_other_lon = 34.1424, -118.1257
    tx_lat, tx_lon = 29.6911, -95.2091

    # Newest first, as /map returns them. The Texas visit is newer, but must
    # not move the California visits with it.
    records = [
        (tx_lat, tx_lon, "Pasadena", "United States", "2026-12-17 13:07:23"),
        (ca_lat, ca_lon, "Pasadena", "United States", "2026-10-29 14:17:50"),
        (ca_other_lat, ca_other_lon, "Pasadena", "United States", "2026-06-09 22:48:54"),
    ]

    points = _point_cloud(records)
    ca_point = points[_land_index(ca_lat, ca_lon)]
    tx_point = points[_land_index(tx_lat, tx_lon)]

    assert ca_point["count"] == 2
    assert _city_counts(ca_point) == {"Pasadena": 2}
    assert tx_point["count"] == 1
    assert _city_counts(tx_point) == {"Pasadena": 1}


def test_new_record_across_cell_boundary_does_not_move_a_city():
    # These points are close enough to be the same city but fall on opposite
    # sides of the coarse land-cell boundary. One visit on the other side
    # must not move the city away from the median location.
    old = (51.7344, -1.333, "Oxford", "United Kingdom", "2026-11-20 11:11:00")
    new = (51.7476, -1.2484, "Oxford", "United Kingdom", "2026-12-18 15:25:53")

    points = _point_cloud([new, old, old])
    oxford_points = [point for point in points if "Oxford" in _city_counts(point)]

    assert len(oxford_points) == 1
    assert oxford_points[0]["count"] == 3
    assert _city_counts(oxford_points[0]) == {"Oxford": 3}
    assert oxford_points[0] == points[_land_index(old[0], old[1])]


def test_quarantine_counts_are_reported_by_reason(capsys):
    print_quarantine_counts([
        ("fingerprint_rotation", 34, 41),
        ("hosting", 12, 20),
    ])
    output = capsys.readouterr().out
    assert "61 blocked visits across 46 aggregated rows" in output
    assert "fingerprint_rotation: 41 blocked visits (34 aggregated rows)" in output
    assert "hosting: 20 blocked visits (12 aggregated rows)" in output


def test_empty_quarantine_counts_are_reported(capsys):
    print_quarantine_counts([])
    assert "Quarantined visits excluded from this map: 0" in capsys.readouterr().out


def test_country_visits_histogram(capsys):
    from datetime import datetime, timezone

    records = [
        (0, 0, "Chicago", "United States", "2026-11-10 00:00:00"),
        (0, 0, "Chicago", "United States", "2026-12-10 00:00:00"),
        (0, 0, "Paris", "France", "2026-12-11 00:00:00"),
        (0, 0, "Paris", "France", "2026-12-12 00:00:00"),
        (0, 0, "Rome", "Italy", "2026-10-01 00:00:00"),
    ]

    print_country_visits(records, now=datetime(2026, 12, 31, tzinfo=timezone.utc))
    output = capsys.readouterr().out

    assert "# = 2026-11, * = 2026-12" in output
    lines = output.splitlines()
    us = next(line for line in lines if line.endswith("United States"))
    france = next(line for line in lines if line.endswith("France"))
    assert us.startswith("     2 | ") and us.count("#") == us.count("*") > 0
    assert france.startswith("     2 | ") and france.count("#") == 0 and france.count("*") > 0
    assert "Italy" not in output
    assert "Total: 4 visit(s) across 2 countries (1 in 2026-11, 3 in 2026-12)." in output


def test_country_visits_histogram_when_empty(capsys):
    from datetime import datetime, timezone

    print_country_visits([], now=datetime(2026, 12, 31, tzinfo=timezone.utc))
    output = capsys.readouterr().out
    assert "# = 2026-11, * = 2026-12" in output
    assert "  (none)" in output
