"""Exercise real ONVIF/Zeep serialization against an in-memory SOAP camera."""

import math
import os
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree

import requests
from onvif import ONVIFError
from urllib3.exceptions import ReadTimeoutError
from zeep.cache import InMemoryCache

import camera_probe

CAMERA = ("camera.invalid", "viewer", "test", 8080)
SOAP = "http://www.w3.org/2003/05/soap-envelope"
RESPONSES = {
    "GetCapabilities": """
        <Capabilities>
          <tt:Events><tt:XAddr>http://0.0.0.0/events</tt:XAddr></tt:Events>
          <tt:Imaging><tt:XAddr>http://0.0.0.0/imaging</tt:XAddr></tt:Imaging>
          <tt:Media><tt:XAddr>http://0.0.0.0/media</tt:XAddr></tt:Media>
          <tt:PTZ><tt:XAddr>http://0.0.0.0/ptz</tt:XAddr></tt:PTZ>
        </Capabilities>""",
    "GetDeviceInformation": """
        <Manufacturer>Test</Manufacturer><Model>Simulated</Model>
        <FirmwareVersion>1</FirmwareVersion><SerialNumber>123</SerialNumber><HardwareId>4</HardwareId>""",
    "GetNetworkInterfaces": """
        <NetworkInterfaces token="eth0"><tt:Enabled>true</tt:Enabled>
          <tt:Info><tt:HwAddress>02:00:00:00:00:01</tt:HwAddress></tt:Info>
        </NetworkInterfaces>""",
    "GetSystemDateAndTime": "<SystemDateAndTime><tt:DateTimeType>NTP</tt:DateTimeType></SystemDateAndTime>",
    "GetProfiles": """
        <Profiles token="video">
          <tt:Name>Video</tt:Name>
          <tt:VideoSourceConfiguration token="input"><tt:SourceToken>sensor</tt:SourceToken></tt:VideoSourceConfiguration>
          <tt:VideoEncoderConfiguration token="encoder">
            <tt:Encoding>H264</tt:Encoding>
            <tt:Resolution><tt:Width>640</tt:Width><tt:Height>360</tt:Height></tt:Resolution>
          </tt:VideoEncoderConfiguration>
        </Profiles>
        <Profiles token="audio">
          <tt:Name>Audio</tt:Name>
          <tt:VideoSourceConfiguration token="input2"><tt:SourceToken>sensor</tt:SourceToken></tt:VideoSourceConfiguration>
          <tt:AudioEncoderConfiguration token="mic"><tt:Encoding>AAC</tt:Encoding></tt:AudioEncoderConfiguration>
          <tt:PTZConfiguration token="motor"><tt:NodeToken>axis</tt:NodeToken></tt:PTZConfiguration>
        </Profiles>""",
    "GetStreamUri": "<MediaUri><tt:Uri>rtsp://camera.invalid/{token}</tt:Uri></MediaUri>",
    "GetImagingSettings": """
        <ImagingSettings><tt:Focus><tt:AutoFocusMode>AUTO</tt:AutoFocusMode></tt:Focus></ImagingSettings>""",
    "GetStatus": """
        <PTZStatus><tt:Position><tt:PanTilt x="0.5" y="0.25"/><tt:Zoom x="0.125"/></tt:Position></PTZStatus>""",
    "GotoPreset": "",
    "AbsoluteMove": "",
    "RelativeMove": "",
}


class OnvifTransportTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.operations = []
        self.delays = {}
        self.enterContext(patch.multiple(
            camera_probe, ONVIF_TIMEOUT_SECONDS=8, ONVIF_CONNECT_TIMEOUT_SECONDS=2,
            ONVIF_READ_TIMEOUT_SECONDS=3, ENABLE_AUDIO=True,
        ))
        self.clock = self.enterContext(patch("time.monotonic", return_value=100.0))
        # The ONVIF constructor removes proxy variables from the environment.
        self.enterContext(patch.dict(os.environ))
        # Only local WSDL files may be loaded. No HTTP requests or disk cache.
        self.enterContext(patch("zeep.cache.SqliteCache", InMemoryCache))
        self.enterContext(patch.object(requests.Session, "request", side_effect=AssertionError("unexpected HTTP")))
        self.enterContext(patch.object(requests.Session, "post", side_effect=self.post))

    def post(self, url, *, data, timeout=None, **kwargs):
        operation = ElementTree.fromstring(data).find(f"{{{SOAP}}}Body")[0]
        self.operations.append(operation)
        namespace, name = operation.tag[1:].split("}")
        token = operation.findtext("{*}ProfileToken") or operation.findtext("{*}VideoSourceToken")
        self.calls.append((name, token, url, timeout))
        self.clock.return_value += self.delays.get((name, token), 0)
        # onvif-zeep can swallow an event subscription error. Check the recorded
        # calls after each operation so such an attempt still fails the test.
        payload = RESPONSES[name].format(token=token)
        response = requests.Response()
        is_fault = payload.startswith("<s:Fault>")
        response.status_code = 500 if is_fault else 200
        response.headers["Content-Type"] = "application/soap+xml"
        body = payload if is_fault else f'<{name}Response xmlns="{namespace}">{payload}</{name}Response>'
        response._content = f"""
            <s:Envelope xmlns:s="{SOAP}" xmlns:tt="http://www.onvif.org/ver10/schema"
                        xmlns:ter="http://www.onvif.org/ver10/error">
              <s:Body>{body}</s:Body>
            </s:Envelope>""".encode()
        return response

    def check_transport(self):
        self.assertEqual(self.calls[0][0], "GetCapabilities")
        self.assertNotIn("CreatePullPointSubscription", [call[0] for call in self.calls])
        for name, token, url, timeout in self.calls:
            with self.subTest(operation=name, token=token):
                self.assertTrue(url.startswith("http://camera.invalid:8080/"), url)
                self.assertIsInstance(timeout, tuple)
                self.assertEqual(len(timeout), 2)
                for seconds in timeout:
                    self.assertTrue(math.isfinite(seconds))
                    self.assertGreater(seconds, 0)
                    self.assertLessEqual(seconds, 10)

    def test_probe_bounds_soap_from_discovery_and_restores_audio_timeout(self):
        device, uri, ptz, mac, drift, video, focus = camera_probe.sync_onvif_probe(*CAMERA)
        self.check_transport()
        self.assertEqual(device.Model, "Simulated")
        self.assertEqual(mac, "02:00:00:00:00:01")
        self.assertIsNone(drift)
        self.assertIsNone(video["fps"])
        self.assertEqual(video["video_source_token"], "sensor")
        self.assertEqual(uri, "rtsp://camera.invalid/video")
        self.assertEqual(ptz, {"pan": 0.5, "tilt": 0.25, "zoom": 0.125})
        self.assertEqual(focus, 1)
        self.assertEqual([c["profile_token"] for c in video["audio_candidates"]], ["audio", "video"])
        timeouts = {(name, token): timeout for name, token, _, timeout in self.calls}
        audio = timeouts["GetStreamUri", "audio"]
        self.assertLessEqual(sum(audio), 2)
        self.assertEqual(timeouts["GetStatus", "audio"], (2, 3))

    def test_two_channels_use_one_sensor_for_media_imaging_and_ptz(self):
        profiles = RESPONSES["GetProfiles"] + """
            <Profiles token="second">
              <tt:Name>Channel 2</tt:Name>
              <tt:VideoSourceConfiguration token="other"><tt:SourceToken>sensor2</tt:SourceToken></tt:VideoSourceConfiguration>
              <tt:VideoEncoderConfiguration token="encoder2"><tt:Encoding>H264</tt:Encoding></tt:VideoEncoderConfiguration>
              <tt:PTZConfiguration token="motor2"><tt:NodeToken>axis2</tt:NodeToken></tt:PTZConfiguration>
            </Profiles>"""
        with patch.dict(RESPONSES, GetProfiles=profiles):
            _, uri, _, _, _, video, _ = camera_probe.sync_onvif_probe(*CAMERA, None, "sensor2")
            camera_probe.sync_onvif_control(*CAMERA, "preset", None, None, None, "7", "second")
        self.check_transport()
        self.assertEqual(uri, "rtsp://camera.invalid/second")
        self.assertEqual(video["video_source_token"], "sensor2")
        self.assertEqual([c["profile_token"] for c in video["audio_candidates"]], ["second"])
        self.assertEqual([(name, token) for name, token, _, _ in self.calls if token], [
            ("GetStreamUri", "second"), ("GetImagingSettings", "sensor2"),
            ("GetStatus", "second"), ("GotoPreset", "second"),
        ])

    def test_partial_moves_omit_unrequested_elements_in_real_soap(self):
        for mode, action, field in (("ptz", "AbsoluteMove", "Position"), ("move", "RelativeMove", "Translation")):
            for coords in ((0.0, -0.5, None), (None, None, 0.0), (0.25, 0.0, 0.5)):
                with self.subTest(mode=mode, coords=coords):
                    result = camera_probe.sync_onvif_control(*CAMERA, mode, *coords, None)
                    self.assertNotIn("None", result)
                    operation = self.operations[-1]
                    self.assertTrue(operation.tag.endswith("}" + action))
                    vector = operation.find("{*}" + field)
                    pan_tilt = vector.find("{*}PanTilt")
                    zoom = vector.find("{*}Zoom")
                    self.assertEqual(pan_tilt is None, coords[0] is None)
                    self.assertEqual(zoom is None, coords[2] is None)
                    if pan_tilt is not None:
                        self.assertEqual((float(pan_tilt.get("x")), float(pan_tilt.get("y"))), coords[:2])
                    if zoom is not None:
                        self.assertEqual(float(zoom.get("x")), coords[2])

    def test_control_bounds_soap_from_discovery_through_ptz(self):
        camera_probe.sync_onvif_control(*CAMERA, "preset", None, None, None, "7")
        self.check_transport()
        self.assertEqual([c[0] for c in self.calls], ["GetCapabilities", "GetProfiles", "GotoPreset"])
        self.assertEqual(self.calls[-1][1], "audio")

    def test_incomplete_source_metadata_cannot_redirect_a_ptz_operation(self):
        profiles = RESPONSES["GetProfiles"].replace(
            '<tt:VideoSourceConfiguration token="input2"><tt:SourceToken>sensor</tt:SourceToken></tt:VideoSourceConfiguration>',
            "",
        )
        with patch.dict(RESPONSES, GetProfiles=profiles):
            _, _, ptz, _, _, video, _ = camera_probe.sync_onvif_probe(*CAMERA, None, "sensor")
            self.assertIsNone(ptz)
            self.assertEqual([c["profile_token"] for c in video["audio_candidates"]], ["audio", "video"])
            for selectors in ((), ("video",), (None, "sensor")):
                with self.assertRaises(camera_probe.ChannelSelectionError):
                    camera_probe.sync_onvif_control(*CAMERA, "preset", None, None, None, "7", *selectors)
        self.check_transport()
        self.assertFalse({"GetStatus", "GotoPreset"} & {call[0] for call in self.calls})

    def test_invalid_optional_xaddrs_do_not_break_media_or_other_capabilities(self):
        for service in ("events", "imaging", "ptz"):
            for invalid in ("", "http://[malformed/unused"):
                with self.subTest(service=service, invalid=invalid):
                    self.calls.clear()
                    capabilities = RESPONSES["GetCapabilities"].replace(f"http://0.0.0.0/{service}", invalid)
                    with patch.dict(RESPONSES, GetCapabilities=capabilities):
                        _, uri, ptz, _, _, _, focus = camera_probe.sync_onvif_probe(*CAMERA)
                    self.check_transport()
                    self.assertEqual(uri, "rtsp://camera.invalid/video")
                    operations = {call[0] for call in self.calls}
                    self.assertEqual("GetStatus" in operations, service != "ptz")
                    self.assertEqual("GetImagingSettings" in operations, service != "imaging")
                    self.assertEqual(ptz is not None, service != "ptz")
                    self.assertEqual(focus, -1 if service == "imaging" else 1)

    def test_unusable_media_xaddr_is_reported_before_any_service_request(self):
        for invalid in ("", "/media", "http://host:bad/media", "ftp://host/media", "http://[bad/media"):
            with self.subTest(invalid=invalid):
                self.calls.clear()
                capabilities = RESPONSES["GetCapabilities"].replace("http://0.0.0.0/media", invalid)
                with patch.dict(RESPONSES, GetCapabilities=capabilities), self.assertRaisesRegex(ONVIFError, "Media"):
                    camera_probe.sync_onvif_probe(*CAMERA)
                self.assertEqual([call[0] for call in self.calls], ["GetCapabilities"])

    def test_ipv6_and_placeholder_hosts_preserve_service_paths_and_query(self):
        capabilities = RESPONSES["GetCapabilities"].replace(
            "http://0.0.0.0/media", "http://[::]:0/onvif/media?channel=1",
        ).replace("http://0.0.0.0/ptz", "https://[::1]:443/onvif/ptz")
        with patch.dict(RESPONSES, GetCapabilities=capabilities):
            camera_probe.sync_onvif_probe("2001:db8::10", *CAMERA[1:])
        urls = {name: url for name, _, url, _ in self.calls}
        self.assertEqual(urls["GetCapabilities"], "http://[2001:db8::10]:8080/onvif/device_service")
        self.assertEqual(urls["GetProfiles"], "http://[2001:db8::10]:8080/onvif/media?channel=1")
        self.assertEqual(urls["GetStatus"], "https://[2001:db8::10]:8080/onvif/ptz")
        self.assertEqual(urls["GetImagingSettings"], "http://[2001:db8::10]:8080/imaging")

    def test_pan_tilt_only_response_keeps_both_axes(self):
        status = RESPONSES["GetStatus"].replace('<tt:Zoom x="0.125"/>', "")
        with patch.dict(RESPONSES, GetStatus=status):
            self.assertEqual(camera_probe.sync_onvif_probe(*CAMERA)[2], {"pan": 0.5, "tilt": 0.25})
        self.check_transport()

    def test_out_of_range_pan_tilt_keeps_zoom_and_an_unset_clock_remains_observable(self):
        limits = """
          <tt:DefaultAbsolutePantTiltPositionSpace>urn:p</tt:DefaultAbsolutePantTiltPositionSpace>
          <tt:PanTiltLimits><tt:Range>
            <tt:URI>urn:p</tt:URI>
            <tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>
            <tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>
          </tt:Range></tt:PanTiltLimits>"""
        profiles = RESPONSES["GetProfiles"].replace("</tt:PTZConfiguration>", limits + "</tt:PTZConfiguration>")
        status = """
          <PTZStatus><tt:Position>
            <tt:PanTilt x="-4" y="99" space="urn:p"/><tt:Zoom x="0"/>
          </tt:Position></PTZStatus>"""
        clock = """
          <SystemDateAndTime><tt:DateTimeType>NTP</tt:DateTimeType>
            <tt:DaylightSavings>false</tt:DaylightSavings>
            <tt:UTCDateTime>
              <tt:Time><tt:Hour>0</tt:Hour><tt:Minute>0</tt:Minute><tt:Second>0</tt:Second></tt:Time>
              <tt:Date><tt:Year>1970</tt:Year><tt:Month>1</tt:Month><tt:Day>1</tt:Day></tt:Date>
            </tt:UTCDateTime>
          </SystemDateAndTime>"""
        with (
            patch.dict(RESPONSES, GetProfiles=profiles, GetStatus=status, GetSystemDateAndTime=clock),
            patch("camera_probe.time.time", return_value=1_700_000_000),
            patch.object(camera_probe, "STRICT_ZERO_PTZ_CHECK", True),
        ):
            result = camera_probe.sync_onvif_probe(*CAMERA)
        self.assertEqual(result[2], {"zoom": 0.0})
        self.assertEqual(result[4], 1_700_000_000)
        self.assertEqual(result[1], "rtsp://camera.invalid/video")

    def test_optional_soap_fault_does_not_invent_a_position_or_focus_mode(self):
        fault = (
            '<s:Fault><s:Code><s:Value>s:Sender</s:Value>'
            '<s:Subcode><s:Value>ter:ActionNotSupported</s:Value></s:Subcode></s:Code>'
            '<s:Reason><s:Text xml:lang="en">Unsupported operation</s:Text></s:Reason></s:Fault>'
        )
        with patch.dict(RESPONSES, GetStatus=fault, GetImagingSettings=fault):
            result = camera_probe.sync_onvif_probe(*CAMERA)
        self.assertEqual(result[1], "rtsp://camera.invalid/video")
        self.assertIsNone(result[2])
        self.assertEqual(result[-1], -1)
        self.assertEqual([c[0] for c in self.calls][-2:], ["GetImagingSettings", "GetStatus"])

    def test_audio_lookup_cannot_extend_an_existing_deadline(self):
        self.delays["GetStreamUri", "video"] = 7.5
        _, _, _, _, _, video, _ = camera_probe.sync_onvif_probe(*CAMERA, deadline=108.0)
        self.assertEqual(video["audio_candidates"][0]["profile_token"], "audio")
        self.check_transport()
        audio = next(t for name, token, _, t in self.calls if (name, token) == ("GetStreamUri", "audio"))
        self.assertLessEqual(sum(audio), 0.5)

    def test_control_does_not_send_a_preset_after_its_deadline(self):
        self.delays["GetProfiles", None] = 9.0
        with self.assertRaises(TimeoutError):
            camera_probe.sync_onvif_control(*CAMERA, "preset", None, None, None, "7", deadline=108.0)
        self.assertEqual([c[0] for c in self.calls], ["GetCapabilities", "GetProfiles"])

    def test_discovery_read_timeout_survives_zeep_wrapping(self):
        with patch.object(requests.Session, "post", side_effect=requests.ReadTimeout("no response")):
            with self.assertRaises(TimeoutError):
                camera_probe.sync_onvif_probe(*CAMERA)
            with self.assertRaises(TimeoutError):
                camera_probe.sync_onvif_control(*CAMERA, "preset", None, None, None, "7")


class OnvifHttpTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        self.response = requests.Response()
        self.send = self.enterContext(patch.object(requests.adapters.HTTPAdapter, "send", return_value=self.response))

    def test_timeout_reading_body_is_also_reported_as_timeout(self):
        self.response.status_code = 200
        self.response.raw = Mock(spec=["stream"])
        self.response.raw.stream.side_effect = ReadTimeoutError(None, "camera.invalid", "slow body")
        with self.assertRaises(TimeoutError):
            camera_probe.sync_onvif_control(*CAMERA, "preset", None, None, None, "7")
        self.send.assert_called_once()

    def test_soap_post_is_never_replayed_on_redirect(self):
        self.response.status_code = 307
        self.response.headers["Location"] = "http://camera.invalid/redirect"
        self.response._content = b""
        self.response._content_consumed = True
        with self.assertRaises(ONVIFError):
            camera_probe.sync_onvif_control(*CAMERA, "preset", None, None, None, "7")
        self.send.assert_called_once()
