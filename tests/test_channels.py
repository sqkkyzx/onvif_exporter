import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import camera_probe

CAMERA = ("camera.invalid", "viewer", "test", 8080)
PRESET = (*CAMERA, "preset", None, None, None, "7")


def profile(token, source=None, *, width=640, codec="H264", audio=False, ptz=False):
    return SimpleNamespace(
        token=token, Name=token,
        VideoSourceConfiguration=SimpleNamespace(SourceToken=source) if source else None,
        VideoEncoderConfiguration=SimpleNamespace(
            Encoding=codec, Resolution=SimpleNamespace(Width=width, Height=360),
        ),
        AudioEncoderConfiguration=object() if audio else None,
        PTZConfiguration=object() if ptz else None,
    )


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.camera = Mock()
        self.camera.devicemgmt.GetNetworkInterfaces.return_value = []
        self.camera.devicemgmt.GetSystemDateAndTime.return_value = None
        self.media = self.camera.create_media_service.return_value
        self.media.create_type.side_effect = lambda _: SimpleNamespace()
        self.media.GetStreamUri.side_effect = lambda req: SimpleNamespace(Uri=f"rtsp://camera.invalid/{req.ProfileToken}")
        self.media.GetProfiles.return_value = [
            profile("a", "A", width=320, audio=True, ptz=True),
            profile("unknown", audio=True, ptz=True),
            profile("b-small", "B"),
            profile("b-main", "B", width=1920, audio=True, ptz=True),
        ]
        self.ptz = self.camera.create_ptz_service.return_value
        self.ptz.create_type.side_effect = lambda _: SimpleNamespace()
        self.ptz.GetStatus.return_value.Position = SimpleNamespace(
            PanTilt=SimpleNamespace(x=0.5, y=0.1), Zoom=SimpleNamespace(x=0.25),
        )
        self.enterContext(patch.object(camera_probe, "camera_session", return_value=nullcontext(self.camera)))
        self.enterContext(patch.multiple(camera_probe, ENABLE_AUDIO=True, PREFER_H264_STREAM=True))

    def test_default_and_source_selection_preserve_codec_and_size_priority(self):
        profiles = self.media.GetProfiles.return_value
        profiles.append(profile("b-tiny", "B", width=160, codec="H265"))
        self.assertEqual(camera_probe.select_video_profile(profiles).token, "a")
        self.assertEqual(camera_probe.select_video_profile(profiles, None, "B").token, "b-small")
        self.assertEqual(camera_probe.select_video_profile(profiles, "b-main", "B").token, "b-main")
        with patch.object(camera_probe, "PREFER_H264_STREAM", False):
            self.assertEqual(camera_probe.select_video_profile(profiles, None, "B").token, "b-tiny")

    def test_secondary_audio_and_ptz_stay_on_the_selected_channel(self):
        _, uri, ptz, _, _, video, _ = camera_probe.sync_onvif_probe(*CAMERA, "b-small", "B")
        self.assertEqual(uri, "rtsp://camera.invalid/b-small")
        self.assertEqual(video["video_source_token"], "B")
        self.assertEqual([c["profile_token"] for c in video["audio_candidates"]], ["b-main", "b-small"])
        self.assertEqual(ptz["pan"], 0.5)
        self.ptz.GetStatus.assert_called_once_with({"ProfileToken": "b-main"})
        for mode, method in (("preset", "GotoPreset"), ("move", "RelativeMove"), ("ptz", "AbsoluteMove")):
            with self.subTest(mode=mode):
                camera_probe.sync_onvif_control(*CAMERA, mode, 0.1, 0.2, 0.3, "7", None, "B")
                self.assertEqual(getattr(self.ptz, method).call_args.args[0].ProfileToken, "b-main")

    def test_mismatched_or_absent_selectors_do_not_fall_back_to_another_channel(self):
        for selectors in [("a", "B"), ("missing", None), (None, "missing"), ("", None), (None, "")]:
            with self.subTest(selectors=selectors):
                with self.assertRaises(camera_probe.ChannelSelectionError):
                    camera_probe.sync_onvif_probe(*CAMERA, *selectors)
                with self.assertRaises(camera_probe.ChannelSelectionError):
                    camera_probe.sync_onvif_control(*PRESET, *selectors)
        with self.assertRaises(camera_probe.ChannelSelectionError):
            camera_probe.sync_onvif_control(*PRESET)
        self.media.GetStreamUri.assert_not_called()
        self.camera.create_ptz_service.assert_not_called()

    def test_no_same_source_ptz_on_multichannel_camera(self):
        self.media.GetProfiles.return_value.pop()  # Channel B still has video, but no PTZ.
        _, _, ptz, _, _, video, _ = camera_probe.sync_onvif_probe(*CAMERA, "b-small")
        self.assertIsNone(ptz)
        self.assertEqual([c["profile_token"] for c in video["audio_candidates"]], ["b-small"])
        with self.assertRaises(camera_probe.ChannelSelectionError):
            camera_probe.sync_onvif_control(*PRESET, "b-small")
        self.camera.create_ptz_service.assert_not_called()

    def test_selected_profile_can_use_its_own_ptz_without_source_metadata(self):
        _, _, ptz, _, _, video, _ = camera_probe.sync_onvif_probe(*CAMERA, "unknown")
        self.assertEqual([c["profile_token"] for c in video["audio_candidates"]], ["unknown"])
        self.assertEqual(ptz["pan"], 0.5)
        self.ptz.GetStatus.assert_called_once_with({"ProfileToken": "unknown"})
        camera_probe.sync_onvif_control(*PRESET, "unknown")
        self.assertEqual(self.ptz.GotoPreset.call_args.args[0].ProfileToken, "unknown")

    def test_missing_source_never_allows_cross_profile_ptz_fallback(self):
        for selected, other in (("A", None), (None, "A"), (None, None), (" ", " ")):
            with self.subTest(selected=selected, other=other):
                self.media.GetProfiles.return_value = [
                    profile("stream", selected), profile("other", other, ptz=True, audio=True),
                ]
                _, _, ptz, _, _, video, _ = camera_probe.sync_onvif_probe(*CAMERA, "stream")
                self.assertIsNone(ptz)
                self.assertEqual([c["profile_token"] for c in video["audio_candidates"]], ["other", "stream"])
                with self.assertRaises(camera_probe.ChannelSelectionError):
                    camera_probe.sync_onvif_control(*PRESET, "stream")
                if selected == "A":
                    with self.assertRaises(camera_probe.ChannelSelectionError):
                        camera_probe.sync_onvif_control(*PRESET, None, "A")
        self.camera.create_ptz_service.assert_not_called()

    def test_control_requires_selector_on_incomplete_multichannel_devices(self):
        for selected, other in (("A", None), (None, "A"), (None, None), (" ", " ")):
            with self.subTest(selected=selected, other=other):
                self.media.GetProfiles.return_value = [
                    profile("first", selected, ptz=True), profile("other", other, ptz=True),
                ]
                with self.assertRaises(camera_probe.ChannelSelectionError):
                    camera_probe.sync_onvif_control(*PRESET)
                with self.assertRaises(camera_probe.ChannelSelectionError):
                    camera_probe.sync_onvif_control(*PRESET, None, " ")
        self.camera.create_ptz_service.assert_not_called()

    def test_profile_tokens_shared_across_sources_are_ambiguous(self):
        self.media.GetProfiles.return_value.append(profile("b-main", "A", audio=True, ptz=True))
        with self.assertRaises(camera_probe.ChannelSelectionError):
            camera_probe.sync_onvif_probe(*CAMERA, "b-main", "B")
        _, _, ptz, _, _, video, _ = camera_probe.sync_onvif_probe(*CAMERA, "b-small")
        self.assertIsNone(ptz)
        self.assertEqual([c["profile_token"] for c in video["audio_candidates"]], ["b-small"])
        with self.assertRaises(camera_probe.ChannelSelectionError):
            camera_probe.sync_onvif_control(*PRESET, "b-small")

    def test_single_camera_without_source_or_ptz_metadata_keeps_legacy_fallback(self):
        self.media.GetProfiles.return_value = [profile("legacy")]
        _, _, ptz, _, _, video, focus = camera_probe.sync_onvif_probe(*CAMERA)
        self.assertEqual(video["video_source_token"], "")
        self.assertEqual(ptz["tilt"], 0.1)
        self.assertEqual(focus, -1)
        self.camera.create_imaging_service.assert_not_called()
        camera_probe.sync_onvif_control(*PRESET)
        self.assertEqual(self.ptz.GotoPreset.call_args.args[0].ProfileToken, "legacy")

    def test_single_known_channel_keeps_stream_fallback_when_ptz_metadata_absent(self):
        self.media.GetProfiles.return_value = [profile("video", "A"), profile("main", "A", width=1920)]
        camera_probe.sync_onvif_probe(*CAMERA)
        self.ptz.GetStatus.assert_called_once_with({"ProfileToken": "video"})
        camera_probe.sync_onvif_control(*PRESET)
        self.assertEqual(self.ptz.GotoPreset.call_args.args[0].ProfileToken, "video")

    def test_each_valid_coordinate_survives_missing_or_nonfinite_axes(self):
        for pan_tilt, zoom, expected in (
            (SimpleNamespace(x=0, y=0), None, {"pan": 0.0, "tilt": 0.0}),
            (None, SimpleNamespace(x=0), {"zoom": 0.0}),
            (SimpleNamespace(x=None, y=0.25), SimpleNamespace(x=float("inf")), {"tilt": 0.25}),
            (SimpleNamespace(x=float("nan"), y=0), SimpleNamespace(x=0), {"tilt": 0.0, "zoom": 0.0}),
            (SimpleNamespace(x=-0.1), SimpleNamespace(x="invalid"), {"pan": -0.1}),
            (None, None, None),
        ):
            with self.subTest(pan_tilt=pan_tilt, zoom=zoom), patch.object(camera_probe, "STRICT_ZERO_PTZ_CHECK", True):
                self.ptz.GetStatus.return_value.Position = SimpleNamespace(PanTilt=pan_tilt, Zoom=zoom)
                _, _, ptz, *_ = camera_probe.sync_onvif_probe(*CAMERA, "a")
                self.assertEqual(ptz, expected)

    def test_declared_limits_filter_only_matching_axes_in_the_same_space(self):
        ns = SimpleNamespace
        bounds = ns(URI="pt", XRange=ns(Min=-1, Max=1), YRange=ns(Min=-1, Max=1))
        config = ns(PanTiltLimits=ns(Range=bounds), DefaultAbsolutePantTiltPositionSpace="pt",
                    ZoomLimits=ns(Range=ns(URI="z", XRange=ns(Min=0, Max=1))))
        position = ns(PanTilt=ns(x=-12, y=500, space="pt"), Zoom=ns(x=0, space="z"))
        self.assertEqual(camera_probe._ptz_coordinates(position, config), {"zoom": 0})
        position.PanTilt = ns(x=-1, y=1.5)
        position.Zoom.x = 1.1
        self.assertEqual(camera_probe._ptz_coordinates(position, config), {"pan": -1})
        position.PanTilt = ns(x=90, y=30, space="degrees")
        self.assertEqual(camera_probe._ptz_coordinates(position, config), {"pan": 90, "tilt": 30})
        bounds.XRange = ns(Min=0, Max=0)
        bounds.YRange = ns(Min=float("nan"), Max=1)
        position.PanTilt.space = "pt"
        self.assertEqual(camera_probe._ptz_coordinates(position, config), {"pan": 90, "tilt": 30})

    def test_strict_zero_check_only_discards_three_complete_zeros(self):
        pos = self.ptz.GetStatus.return_value.Position
        pos.PanTilt.x = pos.PanTilt.y = pos.Zoom.x = 0.0
        with patch.object(camera_probe, "STRICT_ZERO_PTZ_CHECK", False):
            self.assertEqual(camera_probe.sync_onvif_probe(*CAMERA, "a")[2], {"pan": 0, "tilt": 0, "zoom": 0})
        with patch.object(camera_probe, "STRICT_ZERO_PTZ_CHECK", True):
            self.assertIsNone(camera_probe.sync_onvif_probe(*CAMERA, "a")[2])
            pos.Zoom.x = 0.2
            self.assertEqual(camera_probe.sync_onvif_probe(*CAMERA, "a")[2], {"pan": 0, "tilt": 0, "zoom": 0.2})

    def test_empty_device_response_is_a_failed_probe(self):
        self.camera.devicemgmt.GetDeviceInformation.return_value = None
        with self.assertRaises(ValueError):
            camera_probe.sync_onvif_probe(*CAMERA)
        self.media.GetProfiles.assert_not_called()

    def test_disabled_audio_avoids_uri_lookups(self):
        with patch.object(camera_probe, "ENABLE_AUDIO", False):
            _, _, _, _, _, video, _ = camera_probe.sync_onvif_probe(*CAMERA, None, "B")
        self.assertEqual(video["audio_candidates"], [])
        self.media.GetStreamUri.assert_called_once()
        self.assertEqual(self.media.GetStreamUri.call_args.args[0].ProfileToken, "b-small")

    def test_optional_failures_keep_unknowns_and_do_not_log_device_text(self):
        secret = "sensitive-value"
        error = RuntimeError(f"rtsp://user:{secret}@camera.invalid/")
        selected = profile("selected", "A")
        selected.Name = secret
        selected.VideoEncoderConfiguration = None
        self.media.GetProfiles.return_value = [selected, profile("other", "A", audio=True)]
        self.media.GetStreamUri.side_effect = [SimpleNamespace(Uri="rtsp://camera.invalid/selected"), error]
        self.camera.devicemgmt.GetNetworkInterfaces.side_effect = error
        self.camera.devicemgmt.GetSystemDateAndTime.side_effect = error
        self.camera.create_imaging_service.side_effect = error
        self.ptz.GetStatus.side_effect = error
        with self.assertLogs(camera_probe.logger, "DEBUG") as messages:
            _, _, ptz, mac, drift, video, focus = camera_probe.sync_onvif_probe(*CAMERA, "selected")
        self.assertNotIn(secret, " ".join(messages.output))
        self.assertIsNone(ptz)
        self.assertEqual(mac, "unknown")
        self.assertIsNone(drift)
        self.assertEqual(focus, -1)
        for key in ("width", "height", "fps"):
            self.assertIsNone(video[key])
        self.assertEqual([c["profile_token"] for c in video["audio_candidates"]], ["selected"])

    def test_loopback_fix_preserves_ipv6_brackets_and_stream_path(self):
        self.media.GetStreamUri.side_effect = None
        self.media.GetStreamUri.return_value.Uri = "rtsp://[::1]:8554/stream?q=1"
        uri = camera_probe.get_profile_stream_uri(self.media, profile("video"), "2001:db8::10")
        self.assertEqual(uri, "rtsp://[2001:db8::10]:8554/stream?q=1")
