"""Home Assistant stages a stream. Only the mapped Echo can request it."""

import asyncio
import logging
import os
import re
import secrets
import warnings
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from ask_sdk_core.serialize import DefaultSerializer
from ask_sdk_model import RequestEnvelope
from ask_sdk_webservice_support.verifier import RequestVerifier, TimestampVerifier
from cryptography.utils import CryptographyDeprecationWarning
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, TypeAdapter

# ASK still reads the legacy certificate validity properties on each request.
warnings.filterwarnings(
    "ignore",
    message=r"Properties that return a naïve datetime object .*not_valid_(before|after)_utc\.$",
    category=CryptographyDeprecationWarning,
    module=r"ask_sdk_webservice_support\.verifier$",
)

app = FastAPI(openapi_url=None, redirect_slashes=False)
log = logging.getLogger("uvicorn.error")
skill_id = os.environ["SKILL_ID"].strip()
authorization = "Bearer " + os.environ["API_TOKEN"]
host = os.environ["STREAM_HOST"]
devices = TypeAdapter(dict[str, str]).validate_json(os.environ["DEVICES"])
aliases = {device: alias for alias, device in devices.items()}
if (
    not skill_id
    or not os.environ["API_TOKEN"].strip()
    or not re.fullmatch(r"[\w.-]+", host, re.ASCII)
):
    raise ValueError("Set SKILL_ID, API_TOKEN and a bare STREAM_HOST")
if not devices or len(aliases) != len(devices) or not all([*devices, *aliases]):
    raise ValueError("Map each alias to a distinct Alexa device ID")

signature = RequestVerifier()
timestamp = TimestampVerifier()
serializer = DefaultSerializer()


@dataclass
class Stream:
    url: str
    queue: str
    token: str | None = None
    state: Literal["staged", "starting", "playing", "stopped"] = "staged"


streams: dict[str, Stream] = {}


class Submission(BaseModel):
    url: str


async def authenticate(request: Request) -> None:
    if not secrets.compare_digest(
        request.headers.get("authorization", "").encode(), authorization.encode()
    ):
        raise HTTPException(401, "Unauthorized")


@app.get("/streams", dependencies=[Depends(authenticate)])
async def states() -> dict[str, str]:
    # Report the renderer only. MA keeps the queue paused while the Echo is idle.
    return {
        alias: "playing" if alias in streams and streams[alias].state == "playing" else "idle"
        for alias in devices
    }


@app.post("/streams/{alias}", status_code=204, dependencies=[Depends(authenticate)])
async def stage(alias: str, submission: Submission) -> None:
    if alias not in devices:
        raise HTTPException(404, "Unknown device")
    try:
        url = urlsplit(submission.url)
    except ValueError:
        raise HTTPException(400, "Invalid URL") from None
    match = re.fullmatch(
        r"/(?:flow|single)/[\w.-]+/([\w.-]+)/(?:pos/\d+|[\w.-]+)/[\w.-]+\.mp3",
        url.path,
        re.ASCII,
    )
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or not match
        or url.fragment
        or {"..", "."}.intersection(url.path.split("/"))
    ):
        raise HTTPException(400, "Expected a Music Assistant MP3 queue URL")
    streams[alias] = Stream(url._replace(scheme="https", netloc=host).geturl(), match[1])


def verify(headers, body: bytes):
    # ASK fetches signing certificates synchronously. Verify the original bytes
    # (decoded as UTF-8) before deserializing or trusting any device information.
    try:
        raw = body.decode()
        signature.verify(headers, raw, None)
        envelope = serializer.deserialize(raw, RequestEnvelope)
        timestamp.verify(headers, raw, envelope)
        if envelope.context.system.application.application_id != skill_id:
            raise ValueError
        if envelope.session and envelope.session.application.application_id != skill_id:
            raise ValueError
        return envelope.context.system.device.device_id, envelope.request
    except Exception as exc:
        raise HTTPException(400, "Invalid Alexa request") from exc


def reply(directive=None, speech=None):
    response = {"shouldEndSession": True}
    if directive:
        response["directives"] = [directive]
    if speech:
        response["outputSpeech"] = {"type": "PlainText", "text": speech}
    return {"version": "1.0", "response": response}


async def control(queue: str, command: Literal["pause", "resume", "next", "previous"]) -> None:
    # Resume and skip can invoke this skill again through HA. Return to Alexa first.
    try:
        from music_assistant_client import MusicAssistantClient

        async with asyncio.timeout(15):
            async with MusicAssistantClient(
                os.environ["MA_URL"], None, token=os.environ["MA_TOKEN"]
            ) as ma:
                await getattr(ma.player_queues, command)(queue)
    except Exception as exc:  # noqa: BLE001 - keep client secrets out of background task tracebacks
        log.error("MA %s failed for %s (%s)", command, queue, type(exc).__name__)


@app.post("/alexa")
async def alexa(request: Request, tasks: BackgroundTasks):
    device, event = await run_in_threadpool(verify, request.headers, await request.body())
    alias = aliases.get(device)
    stream = streams.get(alias) if alias else None
    kind = event.object_type
    if kind.startswith(("AudioPlayer.", "System.")) or kind == "SessionEndedRequest":
        # Only the current token may update the renderer. Stops never issue commands.
        if alias and stream and stream.token and stream.token == getattr(event, "token", None):
            if kind == "AudioPlayer.PlaybackStarted" and stream.state == "starting":
                stream.state = "playing"
            elif kind == "AudioPlayer.PlaybackStopped":
                stream.state = "stopped"
            elif kind in {"AudioPlayer.PlaybackFinished", "AudioPlayer.PlaybackFailed"}:
                if kind == "AudioPlayer.PlaybackFailed" and event.error:
                    message = re.sub(
                        r"https?://\S+|/(?:flow|single)/\S+", "[stream]", event.error.message or ""
                    )
                    log.warning("%s %s %.250r", alias, event.error.object_type, message)
                del streams[alias]
            log.info("%s %s", alias, kind)
        return {"version": "1.0", "response": {}}

    if not alias:
        log.info("Unmapped Alexa device ID: %s", device)
        return reply(speech="This speaker is not configured.")
    action = event.intent.name if kind == "IntentRequest" else kind
    can_control = bool(os.getenv("MA_TOKEN"))
    match action:
        case (
            "LaunchRequest"
            | "PlayIntent"
            | "AMAZON.ResumeIntent"
            | "PlaybackController.PlayCommandIssued"
        ):
            if not stream:
                return reply(speech="Start music in Music Assistant first.")
            # A flow URL belongs to one MA session. Never replay a consumed URL.
            if stream.state != "staged":
                if stream.state != "stopped":
                    return reply()
                if not can_control:
                    return reply(speech="Resume playback in Music Assistant.")
                tasks.add_task(control, stream.queue, "resume")
                return reply()
            stream.state = "starting"
            stream.token = secrets.token_hex(16)
            return reply(
                {
                    "type": "AudioPlayer.Play",
                    "playBehavior": "REPLACE_ALL",
                    "audioItem": {
                        "stream": {
                            "url": stream.url,
                            "token": stream.token,
                            "offsetInMilliseconds": 0,
                        }
                    },
                }
            )
        case "AMAZON.PauseIntent" | "PlaybackController.PauseCommandIssued":
            if stream and can_control and stream.state == "playing":
                tasks.add_task(control, stream.queue, "pause")
            return reply({"type": "AudioPlayer.Stop"})
        case "AMAZON.StopIntent" | "AMAZON.CancelIntent":
            return reply({"type": "AudioPlayer.Stop"})
        case (
            "AMAZON.NextIntent"
            | "AMAZON.PreviousIntent"
            | "PlaybackController.NextCommandIssued"
            | "PlaybackController.PreviousCommandIssued"
        ):
            if stream and can_control:
                tasks.add_task(control, stream.queue, "next" if "Next" in action else "previous")
                return reply()
            return reply(speech="Change tracks in Music Assistant.")
        case _:
            return reply(speech="Start music in Music Assistant, then open this skill.")
