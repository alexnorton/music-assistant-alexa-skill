import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

env = {
    "SKILL_ID": "skill",
    "API_TOKEN": "secret",
    "STREAM_HOST": "music.example.org",
    "DEVICES": '{"one":"A","two":"B"}',
}
with patch.dict(os.environ, env, clear=True):
    import app

queue_settings = app.Settings.model_validate(
    env | {"MA_TOKEN": "private-token", "MA_URL": "http://ma:8095"}
)

client = TestClient(app.app)
url = "http://ma:8097/flow/session/queue/item/media_player.one.mp3?a=x%2By"
headers = {"Authorization": "Bearer secret"}


def stage(name="one", source=url):
    return client.post(f"/streams/{name}", headers=headers, json={"url": source})


def ask(kind="LaunchRequest", device="A", skill="skill", **fields):
    event = {"type": kind, "timestamp": datetime.now(UTC).isoformat(), **fields}
    system = {"application": {"applicationId": skill}, "device": {"deviceId": device}}
    return client.post("/alexa", json={"context": {"System": system}, "request": event})


def states():
    return client.get("/streams", headers=headers).json()


def start(alias="one", device="A", source=url):
    stage(alias, source)
    directive = ask(device=device).json()["response"]["directives"][0]
    stream = directive["audioItem"]["stream"]
    ask("AudioPlayer.PlaybackStarted", device=device, token=stream["token"])
    return stream


class SettingsTest(unittest.TestCase):
    def test_environment(self):
        settings = app.Settings.model_validate(
            env | {"SKILL_ID": " skill ", "MA_TOKEN": "", "PATH": "/bin"}
        )
        self.assertEqual(settings.skill_id, "skill")
        self.assertEqual(settings.devices, {"one": "A", "two": "B"})
        self.assertIsNone(settings.ma_token)
        self.assertNotIn("private-token", repr(queue_settings))
        self.assertNotIn("secret", queue_settings.model_dump_json())

    def test_required_fields(self):
        for key in env:
            for value in (None, "  "):
                config = env.copy()
                if value is None:
                    del config[key]
                else:
                    config[key] = value
                with (
                    self.subTest(key=key, value=value),
                    self.assertRaises(ValidationError) as error,
                ):
                    app.Settings.model_validate(config)
                self.assertIn(key, str(error.exception))
                self.assertNotIn("secret", str(error.exception))

    def test_invalid_devices(self):
        for value in ("bad-json", "{}", '{" ":"A"}', '{"one":" "}', '{"one":"A","two":"A"}'):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                app.Settings.model_validate(env | {"DEVICES": value})

    def test_invalid_stream_host(self):
        for host in ("https://ma", "ma:8097", "ma/path", "ma..org", "-ma.org", "ma_.org", "a" * 64):
            with self.subTest(host=host), self.assertRaises(ValidationError):
                app.Settings.model_validate(env | {"STREAM_HOST": host})

    def test_queue_configuration(self):
        self.assertIsNone(app.Settings.model_validate(env | {"MA_URL": "http://ma:8095"}).ma_token)
        for invalid in (
            {"MA_TOKEN": "private-token"},
            {"MA_URL": "ftp://ma"},
            {"MA_URL": "invalid"},
            {"MA_URL": "https://user:private-token@ma"},
            {"MA_URL": "https://ma?token=private-token"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError) as error:
                app.Settings.model_validate(env | invalid)
            self.assertNotIn("private-token", str(error.exception))


class AccessTest(unittest.TestCase):
    def setUp(self):
        app.streams.clear()

    def test_private_endpoints_require_token(self):
        for auth in ({}, {"Authorization": "Bearer wrong"}):
            with self.subTest(auth=auth):
                self.assertEqual(client.get("/streams", headers=auth).status_code, 401)
                self.assertEqual(
                    client.post("/streams/one", headers=auth, json={"url": url}).status_code, 401
                )
        self.assertEqual(states(), {"one": "idle", "two": "idle"})
        self.assertEqual(stage("three").status_code, 404)
        self.assertEqual(stage().status_code, 204)

    def test_reject_invalid_streams(self):
        for source in (
            "https://ma/api",
            "http://[invalid",
            url.replace("queue", ".."),
            url.replace("item", "%2e%2e"),
            url.replace("mp3", "flac"),
            url.replace("http:", "file:"),
            url + "#fragment",
        ):
            with self.subTest(source=source):
                response = stage(source=source)
                self.assertEqual(response.status_code, 400)
                self.assertNotIn(source, response.text)
        self.assertFalse(app.streams)

    def test_unsigned_request(self):
        self.assertEqual(ask().status_code, 400)

    def test_wrong_skill(self):
        with patch.object(app.signature, "verify"):
            self.assertEqual(ask(skill="wrong").status_code, 400)

    def test_expired_and_future_timestamps(self):
        with patch.object(app.signature, "verify"):
            for minutes in (-10, 10):
                timestamp = datetime.now(UTC) + timedelta(minutes=minutes)
                self.assertEqual(ask(timestamp=timestamp.isoformat()).status_code, 400)


class PlaybackTest(unittest.TestCase):
    def setUp(self):
        app.streams.clear()
        self.enterContext(patch.object(app.signature, "verify"))

    def test_rewrite_and_unmapped_device(self):
        stage()
        self.assertNotIn("directives", ask(device="C").json()["response"])
        first = ask().json()["response"]["directives"][0]
        self.assertEqual(first["type"], "AudioPlayer.Play")
        stream = first["audioItem"]["stream"]
        self.assertEqual(stream["url"], url.replace("http://ma:8097", "https://music.example.org"))
        self.assertEqual(states()["one"], "idle")

    def test_independent_speakers(self):
        first = start()
        second = start("two", "B", url.replace("flow", "single").replace("item", "pos/2"))
        self.assertIn("/pos/2/", second["url"])
        self.assertEqual(states(), {"one": "playing", "two": "playing"})
        ask("AudioPlayer.PlaybackStopped", device="B", token=first["token"])
        ask("AudioPlayer.PlaybackFinished", token=first["token"])
        self.assertEqual(states(), {"one": "idle", "two": "playing"})

    def test_duplicate_and_late_events_without_queue_control(self):
        token = start()["token"]
        ask("AudioPlayer.PlaybackNearlyFinished", token=token)
        self.assertEqual(states()["one"], "playing")
        pause = ask("IntentRequest", intent={"name": "AMAZON.PauseIntent"})
        self.assertIn("AudioPlayer.Stop", pause.text)
        for event in ("Stopped", "Stopped", "Started"):
            ask("AudioPlayer.Playback" + event, token=token)
        self.assertEqual(states()["one"], "idle")
        self.assertNotIn("AudioPlayer.Play", ask("PlaybackController.PlayCommandIssued").text)

    def test_replaced_stream_ignores_old_events(self):
        old = start()
        new = start(source=url.replace("session", "fresh"))
        self.assertIn("/fresh/", new["url"])
        for event in ("Stopped", "Finished", "Failed"):
            ask("AudioPlayer.Playback" + event, token=old["token"])
        self.assertEqual(states()["one"], "playing")
        self.assertEqual(app.streams["one"].token, new["token"])

    def test_failed_stream_is_removed_and_url_redacted(self):
        token = start()["token"]
        with self.assertLogs(app.log, level="WARNING") as logs:
            ask(
                "AudioPlayer.PlaybackFailed",
                token=token,
                error={"type": "MEDIA_ERROR_SERVICE_UNAVAILABLE", "message": "Failed " + url},
            )
        self.assertNotIn("session", str(logs.output))
        self.assertNotIn("one", app.streams)

    @patch.object(app, "settings", queue_settings)
    def test_queue_commands(self):
        token = start()["token"]
        with patch("app.control") as control:
            for intent in ("Next", "Previous", "Pause"):
                ask("IntentRequest", intent={"name": f"AMAZON.{intent}Intent"})
                control.assert_awaited_once_with("queue", intent.lower())
                control.reset_mock()
            ask("AudioPlayer.PlaybackStopped", token=token)
            control.assert_not_called()
            response = ask("IntentRequest", intent={"name": "AMAZON.ResumeIntent"})
            control.assert_awaited_once_with("queue", "resume")
            self.assertNotIn("AudioPlayer.Play", response.text)

    @patch.object(app, "settings", queue_settings)
    def test_connection_failure_does_not_log_credentials(self):
        start()
        with (
            patch(
                "music_assistant_client.MusicAssistantClient",
                side_effect=ConnectionError("private-token"),
            ),
            self.assertLogs(app.log, level="ERROR") as logs,
        ):
            response = ask("IntentRequest", intent={"name": "AMAZON.NextIntent"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("ConnectionError", str(logs.output))
        self.assertNotIn("private-token", str(logs.output))
