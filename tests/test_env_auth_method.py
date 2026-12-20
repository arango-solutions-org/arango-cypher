"""Tests for :func:`arango_cypher._env.arango_auth_method`, the one rule the
CLI and the catalog sync use to choose how python-arango signs in."""

from __future__ import annotations

import pytest

from arango_cypher._env import arango_auth_method


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://prod.demo.pilot.arango.ai", "jwt"),
        ("HTTPS://cluster.example:8529/", "jwt"),
        ("  https://cluster.example", "jwt"),
        ("http://localhost:8529", "basic"),
        ("localhost:8529", "basic"),
        ("", "basic"),
    ],
)
def test_default_follows_the_scheme(url: str, expected: str) -> None:
    assert arango_auth_method(url) == expected


@pytest.mark.parametrize(
    ("override", "expected"),
    [("basic", "basic"), ("BASIC", "basic"), (" jwt ", "jwt"), ("Jwt", "jwt")],
)
def test_override_wins(override: str, expected: str) -> None:
    assert arango_auth_method("https://cluster.example", override) == expected
    assert arango_auth_method("http://localhost:8529", override) == expected


@pytest.mark.parametrize("override", [None, "", "  ", "token", "oauth", "basic,jwt"])
def test_unrecognised_override_falls_back_to_the_scheme(override: str | None) -> None:
    assert arango_auth_method("https://cluster.example", override) == "jwt"
    assert arango_auth_method("http://localhost:8529", override) == "basic"
