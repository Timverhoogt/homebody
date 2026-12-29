"""Owner/CSRF protection is supplied by the existing dashboard middleware."""

from collections.abc import Callable
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator


class RadioOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    output: str = Field(pattern=r"^(reachy|[0-9a-f]{32})$")


class RadioVolume(BaseModel):
    model_config = ConfigDict(extra="forbid")
    output: str = Field(pattern=r"^[0-9a-f]{32}$")
    session: str = Field(pattern=r"^([0-9a-f]{32})?$")
    volume: StrictInt = Field(ge=0, le=100)


class RadioChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session: str = Field(default="", pattern=r"^[0-9a-f]{32}$")
    action: Literal["still", "gentle", "groovy", "stop", "play", "lofi", "npo_radio_2"]

    @model_validator(mode="after")
    def require_playback(self):
        if not self.session and self.action not in ("play", "lofi", "npo_radio_2"):
            raise ValueError("Radio playback session required")
        return self


class SpeakerChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    volume: StrictInt | None = Field(default=None, ge=0, le=100)
    muted: StrictBool | None = None

    @model_validator(mode="after")
    def exactly_one_change(self):
        if (self.volume is None) == (self.muted is None):
            raise ValueError("Supply exactly one of volume or muted")
        return self


def register(app: FastAPI, runtime: Callable[[], Any]) -> None:
    def ready():
        value = runtime()
        if value is None:
            raise HTTPException(409, "Reachy is still starting up")
        return value

    @app.get("/api/audio/radio")
    def radio(response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        try:
            return ready().owner_radio()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc), headers={"Cache-Control": "no-store"}) from exc

    def owner_check(request: Request) -> Callable[[], None]:
        device_id = (getattr(request.state, "owner", None) or {}).get("id", "")

        def require_owner() -> None:
            if not device_id or not app.state.owner_store.device_active(device_id):
                raise HTTPException(401, "Pair this device as Owner first", headers={"Cache-Control": "no-store"})

        return require_owner

    @app.get("/api/audio/radio/output")
    def radio_outputs(request: Request, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        try:
            return ready().radio_outputs(owner_check(request))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc), headers={"Cache-Control": "no-store"}) from exc

    @app.post("/api/audio/radio/output")
    def radio_output(payload: RadioOutput, request: Request, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        try:
            return ready().radio_outputs(owner_check(request), payload.output)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc), headers={"Cache-Control": "no-store"}) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(500, "Could not save radio output", headers={"Cache-Control": "no-store"}) from exc

    @app.post("/api/audio/radio/volume")
    def radio_volume(payload: RadioVolume, request: Request, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        try:
            return ready().set_radio_volume(payload.output, payload.session, payload.volume, owner_check(request))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc), headers={"Cache-Control": "no-store"}) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(500, "Could not save radio volume", headers={"Cache-Control": "no-store"}) from exc

    @app.post("/api/audio/radio")
    def radio_change(payload: RadioChange, request: Request, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        try:
            return ready().change_radio(payload.action, session=payload.session, require_owner=owner_check(request))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc), headers={"Cache-Control": "no-store"}) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(500, "Could not save radio settings", headers={"Cache-Control": "no-store"}) from exc

    @app.get("/api/audio/volume")
    def current(response: Response) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        try:
            return ready().speaker_volume()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc), headers={"Cache-Control": "no-store"}) from exc

    @app.post("/api/audio/volume")
    def change(payload: SpeakerChange, response: Response) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        try:
            return ready().set_speaker_volume(volume=payload.volume, muted=payload.muted)
        except ValueError as exc:
            raise HTTPException(422, str(exc), headers={"Cache-Control": "no-store"}) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc), headers={"Cache-Control": "no-store"}) from exc
