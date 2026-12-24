"""
Tests for who may read and delete a scan, and for the operational endpoints.

Rules under test:

  * A scan submitted with a valid API key belongs to that key.  Only requests
    that carry the same key can list, read or delete it.  Everyone else gets
    the same 404 as for an ID that does not exist.
  * A scan submitted without a key has no owner.  Anyone can list and read
    it; nobody can delete it through the API.
  * ``/metrics``, ``/api/v1/info``, ``/api/v1/performance`` and
    ``/api/v1/cache/invalidate`` need a valid key unless DEBUG is on.
"""

import uuid

import pytest

from app.core.auth import create_api_key
from app.core.config import settings
from app.models.scan import Scan

VALID_SOL = "pragma solidity ^0.8.0; contract Safe { uint256 public x; }"


@pytest.fixture
def alice(db_session):
    raw_key, _model = create_api_key(db_session, name="alice")
    return {"X-API-Key": raw_key}


@pytest.fixture
def bob(db_session):
    raw_key, _model = create_api_key(db_session, name="bob")
    return {"X-API-Key": raw_key}


def submit(client, headers=None):
    """Submit a scan and return its ID.  The contract name is unique per call."""
    name = f"Owned{uuid.uuid4().hex[:12]}"
    response = client.post(
        "/api/v1/scan",
        json={"source_code": VALID_SOL, "contract_name": name},
        headers=headers or {},
    )
    assert response.status_code == 200, response.text
    return response.json()["scan_id"]


def listed_ids(client, headers=None):
    ids = []
    skip = 0
    while True:
        response = client.get(f"/api/v1/scans?skip={skip}&limit=100", headers=headers or {})
        assert response.status_code == 200, response.text
        page = response.json()
        ids.extend(item["scan_id"] for item in page["items"])
        if not page["has_more"]:
            return ids
        skip += 100


class TestScanOwnership:
    def test_scan_records_the_key_that_created_it(self, client, db_session, alice):
        scan_id = submit(client, alice)
        owner = db_session.get(Scan, scan_id).api_key_id
        assert owner is not None

    def test_scan_without_key_has_no_owner(self, client, db_session):
        scan_id = submit(client)
        assert db_session.get(Scan, scan_id).api_key_id is None

    def test_owner_can_read_own_scan(self, client, alice):
        scan_id = submit(client, alice)
        assert client.get(f"/api/v1/scans/{scan_id}", headers=alice).status_code == 200

    def test_other_key_cannot_read_scan(self, client, alice, bob):
        scan_id = submit(client, alice)
        response = client.get(f"/api/v1/scans/{scan_id}", headers=bob)
        assert response.status_code == 404

    def test_anonymous_caller_cannot_read_owned_scan(self, client, alice):
        scan_id = submit(client, alice)
        assert client.get(f"/api/v1/scans/{scan_id}").status_code == 404

    def test_refusal_is_indistinguishable_from_a_missing_scan(self, client, alice, bob):
        scan_id = submit(client, alice)
        refused = client.get(f"/api/v1/scans/{scan_id}", headers=bob)
        missing = client.get("/api/v1/scans/987654321", headers=bob)
        assert refused.status_code == missing.status_code == 404
        assert set(refused.json()) == set(missing.json())

    def test_invalid_key_is_refused_before_ownership_is_checked(self, client, alice):
        scan_id = submit(client, alice)
        response = client.get(f"/api/v1/scans/{scan_id}", headers={"X-API-Key": "bsc_wrong"})
        assert response.status_code == 401

    def test_anonymous_scan_is_readable_by_anyone(self, client, alice):
        scan_id = submit(client)
        assert client.get(f"/api/v1/scans/{scan_id}").status_code == 200
        assert client.get(f"/api/v1/scans/{scan_id}", headers=alice).status_code == 200

    def test_list_contains_only_the_callers_scans(self, client, alice, bob):
        alice_scan = submit(client, alice)
        bob_scan = submit(client, bob)
        anonymous_scan = submit(client)

        assert listed_ids(client, alice) == [alice_scan]
        assert listed_ids(client, bob) == [bob_scan]

        anonymous_listing = listed_ids(client)
        assert anonymous_scan in anonymous_listing
        assert alice_scan not in anonymous_listing
        assert bob_scan not in anonymous_listing

    def test_list_total_does_not_count_other_callers_scans(self, client, alice, bob):
        submit(client, alice)
        submit(client, alice)
        submit(client, bob)
        assert client.get("/api/v1/scans", headers=alice).json()["total"] == 2
        assert client.get("/api/v1/scans", headers=bob).json()["total"] == 1

    def test_file_upload_scan_is_owned(self, client, db_session, alice, bob):
        response = client.post(
            "/api/v1/scan/file",
            files={"file": ("Owned.sol", VALID_SOL.encode(), "text/plain")},
            headers=alice,
        )
        assert response.status_code == 200
        scan_id = response.json()["scan_id"]
        assert db_session.get(Scan, scan_id).api_key_id is not None
        assert client.get(f"/api/v1/scans/{scan_id}", headers=bob).status_code == 404


class TestScanDeletion:
    def test_delete_requires_a_key(self, client, db_session, alice):
        scan_id = submit(client, alice)
        assert client.delete(f"/api/v1/scans/{scan_id}").status_code == 401
        assert db_session.get(Scan, scan_id) is not None

    def test_delete_with_invalid_key_is_refused(self, client, db_session, alice):
        scan_id = submit(client, alice)
        response = client.delete(f"/api/v1/scans/{scan_id}", headers={"X-API-Key": "bsc_wrong"})
        assert response.status_code == 401
        assert db_session.get(Scan, scan_id) is not None

    def test_other_key_cannot_delete_scan(self, client, db_session, alice, bob):
        """Previously any valid key could delete any scan."""
        scan_id = submit(client, alice)
        assert client.delete(f"/api/v1/scans/{scan_id}", headers=bob).status_code == 404
        db_session.expire_all()
        assert db_session.get(Scan, scan_id) is not None

    def test_owner_can_delete_own_scan(self, client, db_session, alice):
        scan_id = submit(client, alice)
        assert client.delete(f"/api/v1/scans/{scan_id}", headers=alice).status_code == 200
        db_session.expire_all()
        assert db_session.get(Scan, scan_id) is None
        assert client.get(f"/api/v1/scans/{scan_id}", headers=alice).status_code == 404

    def test_anonymous_scan_cannot_be_deleted(self, client, db_session, alice):
        scan_id = submit(client)
        assert client.delete(f"/api/v1/scans/{scan_id}", headers=alice).status_code == 404
        db_session.expire_all()
        assert db_session.get(Scan, scan_id) is not None

    def test_delete_unknown_scan(self, client, alice):
        assert client.delete("/api/v1/scans/987654321", headers=alice).status_code == 404


OPERATIONAL_GETS = ["/metrics", "/api/v1/info", "/api/v1/performance"]


class TestOperationalEndpoints:
    @pytest.mark.parametrize("path", OPERATIONAL_GETS)
    def test_refused_without_key(self, client, path):
        assert settings.DEBUG is False
        response = client.get(path)
        assert response.status_code == 401

    @pytest.mark.parametrize("path", OPERATIONAL_GETS)
    def test_refused_with_unknown_key(self, client, path):
        assert client.get(path, headers={"X-API-Key": "bsc_wrong"}).status_code == 401

    @pytest.mark.parametrize("path", OPERATIONAL_GETS)
    def test_allowed_with_valid_key(self, client, alice, path):
        assert client.get(path, headers=alice).status_code == 200

    @pytest.mark.parametrize("path", OPERATIONAL_GETS)
    def test_open_in_debug_mode(self, client, monkeypatch, path):
        monkeypatch.setattr(settings, "DEBUG", True)
        assert client.get(path).status_code == 200

    @pytest.mark.parametrize("path", OPERATIONAL_GETS)
    def test_unknown_key_is_refused_even_in_debug_mode(self, client, monkeypatch, path):
        monkeypatch.setattr(settings, "DEBUG", True)
        assert client.get(path, headers={"X-API-Key": "bsc_wrong"}).status_code == 401

    def test_cache_invalidation_needs_a_key(self, client, alice):
        assert client.post("/api/v1/cache/invalidate").status_code == 401
        assert client.post("/api/v1/cache/invalidate", headers=alice).status_code == 200

    def test_health_and_root_stay_public(self, client):
        assert client.get("/health").status_code == 200
        assert client.get("/health/live").status_code == 200
        assert client.get("/").status_code == 200


class TestMetricLabels:
    def test_unknown_paths_do_not_create_metric_series(self, client, alice):
        """
        Request counters are labelled with the route template.  A caller who
        requests random URLs must not be able to add one series per URL.
        """
        marker = uuid.uuid4().hex
        for index in range(25):
            client.get(f"/no-such-route-{marker}-{index}")

        metrics = client.get("/metrics", headers=alice).text
        assert marker not in metrics
        assert 'endpoint="unmatched"' in metrics

    def test_path_parameters_are_not_expanded_into_labels(self, client, alice):
        first = submit(client, alice)
        second = submit(client, alice)
        client.get(f"/api/v1/scans/{first}", headers=alice)
        client.get(f"/api/v1/scans/{second}", headers=alice)

        metrics = client.get("/metrics", headers=alice).text
        assert 'endpoint="/api/v1/scans/{scan_id}"' in metrics
        assert f'endpoint="/api/v1/scans/{first}"' not in metrics
        assert f'endpoint="/api/v1/scans/{second}"' not in metrics
