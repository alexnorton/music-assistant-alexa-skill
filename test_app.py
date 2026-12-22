import os
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from fastapi.testclient import TestClient

os.environ.update(SKILL_ID="skill", API_TOKEN="secret", STREAM_HOST="music.example.org",
                  DEVICES='{"one":"A","two":"B"}', MA_TOKEN="")
import app

client = TestClient(app.app)
url = "http://ma:8097/flow/session/queue/item/media_player.one.mp3?a=x%2By"
headers = {"Authorization": "Bearer secret"}


def stage(name="one", source=url):
    return client.post(f"/streams/{name}", headers=headers, json={"url": source})


def ask(kind="LaunchRequest", device="A", skill="skill", **fields):
    event = {"type": kind, "timestamp": datetime.now(UTC).isoformat(), **fields}
    system = {"application": {"applicationId": skill}, "device": {"deviceId": device}}
    return client.post("/alexa", json={"context": {"System": system}, "request": event})


class SkillTest(unittest.TestCase):
    def setUp(self):
        app.streams.clear()

    def test_access(self):
        self.assertEqual(client.get("/streams").status_code, 401)
        self.assertEqual(client.get("/streams", headers=headers).json(), {"one": "idle", "two": "idle"})
        self.assertEqual(client.post("/streams/one", json={"url": url}).status_code, 401)
        self.assertEqual(stage("three").status_code, 404)
        for source in ("https://ma/api", url.replace("queue", ".."), url.replace("mp3", "flac")):
            self.assertEqual(stage(source=source).status_code, 400)
        self.assertEqual(ask().status_code, 400)
        with patch.object(app.signature, "verify"):
            self.assertEqual(ask(skill="wrong").status_code, 400)
            self.assertEqual(ask(timestamp="2020-01-01T00:00:00Z").status_code, 400)

    @patch.object(app.signature, "verify")
    def test_playback(self, verify):
        self.assertEqual(stage().status_code, 204)
        stage("two", url.replace("flow", "single").replace("item", "pos/2"))
        self.assertNotIn("directives", ask(device="C").json()["response"])
        first = ask().json()["response"]["directives"][0]
        self.assertEqual(first["type"], "AudioPlayer.Play")
        stream = first["audioItem"]["stream"]
        self.assertEqual(stream["url"], url.replace("http://ma:8097", "https://music.example.org"))
        self.assertIn("/pos/2/", ask(device="B").text)
        ask("AudioPlayer.PlaybackStarted", token=stream["token"])
        ask("AudioPlayer.PlaybackNearlyFinished", token=stream["token"])
        self.assertEqual(client.get("/streams", headers=headers).json(), {"one": "playing", "two": "idle"})
        pause = ask("IntentRequest", intent={"name": "AMAZON.PauseIntent"})
        self.assertIn("AudioPlayer.Stop", pause.text)
        ask("AudioPlayer.PlaybackStopped", token=stream["token"])
        ask("AudioPlayer.PlaybackStarted", token=stream["token"])
        self.assertEqual(client.get("/streams", headers=headers).json()["one"], "idle")
        self.assertNotIn("AudioPlayer.Play", ask("PlaybackController.PlayCommandIssued").text)
        stage(source=url.replace("session", "fresh"))
        self.assertIn("/fresh/", ask().text)
        ask("AudioPlayer.PlaybackFinished", token=stream["token"])
        self.assertIn("one", app.streams)
        with self.assertLogs(app.log, level="WARNING") as logs:
            ask("AudioPlayer.PlaybackFailed", token=app.streams["one"].token,
                error={"type": "MEDIA_ERROR_SERVICE_UNAVAILABLE", "message": "Failed " + url})
        self.assertNotIn("session", str(logs.output))
        self.assertEqual(list(app.streams), ["two"])

    @patch.object(app.signature, "verify")
    @patch.dict(os.environ, MA_TOKEN="test")
    def test_queue(self, verify):
        stage()
        ask()
        token = app.streams["one"].token
        ask("AudioPlayer.PlaybackStarted", token=token)
        with patch("app.control") as control:
            ask("IntentRequest", intent={"name": "AMAZON.NextIntent"})
            control.assert_awaited_once_with("queue", "next")
            control.reset_mock()
            ask("IntentRequest", intent={"name": "AMAZON.PauseIntent"})
            ask("AudioPlayer.PlaybackStopped", token=token)
            control.assert_awaited_once_with("queue", "pause")
            control.reset_mock()
            response = ask("IntentRequest", intent={"name": "AMAZON.ResumeIntent"})
            control.assert_awaited_once_with("queue", "resume")
            self.assertNotIn("AudioPlayer.Play", response.text)
