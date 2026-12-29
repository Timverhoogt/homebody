"""Owner-only update APIs. The only machine exception is token-authenticated health, not control."""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from .update_worker import config, driver_for
from .updates import (
    ACTIVE,
    Store,
    atomic_json,
    compatible_host,
    configured_path,
    discover,
    installed_identity,
    require_safe,
    version,
)


class InstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: str = Field(max_length=16)
    release_id: StrictInt
    standby: StrictBool = False  # Old dashboards never confirmed movement.


class LaterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    release_id: StrictInt


class AcknowledgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class UpdateService:
    def __init__(self, root: Path):
        self.root = root
        self.lock = threading.Lock()

    def store(self) -> Store:
        path = configured_path()
        return Store(Path(config(path)["state"])) if path else Store(self.root)

    def supported(self) -> tuple[bool, str]:
        try:
            path = configured_path()
            if path is None:
                raise ValueError("One-time external updater setup is required (unsupported install topology)")
            value = config(path)
            if not compatible_host():
                raise ValueError("Supported topology requires Linux and Python 3.11 or 3.12")
            if Path(__file__).resolve() != (Path(value["current"]).resolve() / "homebody/update_api.py"):
                raise ValueError("Running app is not the configured managed slot")
            heartbeat = json.loads((Path(value["state"]) / "worker.json").read_text())
            if (type(heartbeat.get("heartbeat")) not in (int, float)
                    or not 0 <= time.time() - heartbeat["heartbeat"] < 15
                    or type(heartbeat.get("pid")) is not int or heartbeat["pid"] <= 0):
                raise ValueError("External updater is unavailable; check its service")
            try:
                os.kill(heartbeat["pid"], 0)
            except (OSError, OverflowError) as exc:
                raise ValueError("External updater is unavailable; check its service") from exc
            return True, ""
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            return False, str(exc)

    def status(self) -> dict:
        supported, reason = self.supported()
        current = installed_identity()
        try:
            state = self.store().read()
            cache = self.root / "catalog.json"
            catalog = json.loads(cache.read_text()) if cache.exists() else {
                "available": None, "notes": [], "checked_at": None, "error": ""}
        except (OSError, ValueError) as exc:
            state = {"job": None, "history": []}
            catalog = {"available": None, "notes": [], "error": str(exc)}
        # A pre-install catalog survives restart. Never offer the installed (or an older)
        # version again; retain completion history and errors independently of that offer.
        available = catalog.get("available")
        if available:
            try:
                if version(available["version"]) <= version(current["version"]):
                    catalog = {**catalog, "available": None, "notes": []}
            except (KeyError, TypeError, ValueError):
                catalog = {**catalog, "available": None, "notes": [],
                           "error": "Saved update offer is invalid. Check for Reachy updates again."}
        return {"current": current, "supported": supported, "reason": reason, **catalog, **state}

    def check(self) -> dict:
        with self.lock:
            path = self.root / "catalog.json"
            previous = json.loads(path.read_text()) if path.exists() else {}
            catalog = {"available": None, "notes": [], "checked_at": time.time(), "error": "",
                       "deferred_release_id": previous.get("deferred_release_id")}
            try:
                catalog.update(discover(installed_identity()["version"]))
            except Exception as exc:
                # Clear stale offers on every failure; never quietly install an old unverified preview.
                catalog["error"] = f"Release check failed: {type(exc).__name__}: {str(exc)[:200]}"
            atomic_json(self.root / "catalog.json", catalog)
            return self.status()

    def install(self, request: InstallRequest, runtime, *, require_owner: Callable[[], None] | None = None) -> dict:
        deadline = time.monotonic() + 30
        if not self.lock.acquire(blocking=False):
            raise ValueError("An update request is already in progress")
        try:
            guard = runtime.update_guard() if runtime is not None and request.standby else None
            supported, reason = self.supported()
            if not supported:
                raise ValueError(reason)
            if request.confirm != "INSTALL" or runtime is None:
                raise ValueError("Explicit INSTALL confirmation and a ready runtime are required")
            if request.standby and require_owner is None:
                raise ValueError("An active Owner device must confirm Standby")
            preview = self.status().get("available")
            if not preview or preview["release_id"] != request.release_id:
                raise ValueError("Preview this exact release before confirming install")
            fresh = discover(installed_identity()["version"])
            if fresh["available"] != preview:
                raise ValueError("Release changed; check and preview again")
            value = config(configured_path())
            driver = driver_for(value)
            if request.standby:
                driver.preflight_standby()
            else:
                driver.preflight()
            driver.check_manifest(preview)

            def revalidate():
                # Slow discovery and the physical check can each outlive a worker
                # heartbeat, the owner's pairing, or the original Stop generation.
                supported, reason = self.supported()
                if not supported:
                    raise ValueError(reason)
                if require_owner is not None:
                    require_owner()
                if guard is not None:
                    guard()

            def before_standby():
                job = self.store().read()["job"]
                if job and job["state"] in ACTIVE:
                    raise ValueError("An update is already running")
                revalidate()
                if time.monotonic() > deadline:
                    raise ValueError("Standby confirmation expired. Review the update again.")

            def enqueue():
                if request.standby:
                    driver.verify_standby()
                    require_safe(runtime.status())
                return self.store().enqueue(preview, installed_identity()["version"], fresh["notes"],
                                            before_commit=revalidate)

            if request.standby:
                return runtime.reserve_update(enqueue, standby=before_standby)
            return runtime.reserve_update(enqueue)
        finally:
            self.lock.release()


def register(app, runtime, root: Path) -> None:
    service = UpdateService(root)
    app.state.updates = service

    @app.get("/api/updates")
    def status():
        return service.status()

    @app.post("/api/updates/check")
    def check():
        return service.check()

    @app.post("/api/updates/install")
    def install(body: InstallRequest, request: Request):
        device_id = (getattr(request.state, "owner", None) or {}).get("id", "")

        def require_owner() -> None:
            if not device_id or not app.state.owner_store.device_active(device_id):
                raise HTTPException(401, "Pair this device as Owner first")

        try:
            return service.install(body, runtime(), require_owner=require_owner)
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/updates/later")
    def later(body: LaterRequest):
        with service.lock:
            path = service.root / "catalog.json"
            catalog = json.loads(path.read_text()) if path.exists() else {}
            if not catalog.get("available") or catalog["available"]["release_id"] != body.release_id:
                raise HTTPException(409, "Release is no longer available")
            catalog["deferred_release_id"] = body.release_id
            atomic_json(path, catalog)
            return service.status()

    @app.post("/api/updates/acknowledge")
    def acknowledge(body: AcknowledgeRequest):
        service.store().acknowledge(body.job_id)
        return service.status()

    @app.get("/api/updates/health")
    def health(request: Request):
        path = configured_path()
        try:
            value = config(path) if path else {}
            token = value.get("health_token", "")
        except (OSError, ValueError):
            token = ""
        if not token or not secrets.compare_digest(request.headers.get("authorization", ""), f"Bearer {token}"):
            raise HTTPException(401, "Unauthorized")
        healthy = False
        active = runtime()
        if active is not None:
            try:
                require_safe(active.status())
                healthy = active.control_ready and not active.stop_event.is_set()
            except (ValueError, AttributeError):
                pass
        return {"app": "homebody", "release": installed_identity(), "healthy": healthy}
