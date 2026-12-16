"""Validate the ONVIF definitions used by the packaged exporter without a camera."""

from onvif import SERVICES, ONVIFCamera
from zeep.transports import Transport

_OPERATIONS = {
    "devicemgmt": ("GetDeviceInformation", {}),
    "media": ("GetProfiles", {}),
    "ptz": ("GetStatus", {"ProfileToken": "profile"}),
    "imaging": ("GetImagingSettings", {"VideoSourceToken": "video"}),
    "events": ("GetEventProperties", {}),
}


class _OfflineCamera(ONVIFCamera):
    def update_xaddrs(self):
        # Skip network discovery and event subscriptions. Keep the default WSDL path.
        self.dt_diff = None
        self.xaddrs = {SERVICES[name]["ns"]: "http://offline.invalid" for name in _OPERATIONS}


def check_wsdl() -> None:
    transport = Transport()
    # Even schema imports must resolve locally.
    transport.session.adapters.clear()
    camera = _OfflineCamera("offline.invalid", 80, "", "", no_cache=True, transport=transport)
    for name, (operation, params) in _OPERATIONS.items():
        service = camera.create_onvif_service(name)
        service.zeep_client.create_message(service.ws_client, operation, **params)
    print("ONVIF WSDL OK (" + ", ".join(_OPERATIONS) + ")")
