"""Wi-Fi Direct discovery and a temporary WFD source profile via libnm."""

import sys
import time
import uuid
from contextlib import contextmanager
from ipaddress import IPv4Interface

import gi

gi.require_version("NM", "1.0")
from gi.repository import Gio, GLib, NM

# WFD Device Information subelement: available source, WSD, TCP 7236, 200 Mb/s.
RTSP_PORT = 7236
WFD_IE = bytes.fromhex("00 0006 0090 1c44 00c8")


def profile(mac):
    connection = NM.SimpleConnection.new()
    connection.add_setting(NM.SettingConnection(
        id="xcast", uuid=str(uuid.uuid4()), type="wifi-p2p", autoconnect=False,
    ))
    connection.add_setting(NM.SettingWifiP2P(
        peer=mac, wfd_ies=GLib.Bytes.new(WFD_IE),
    ))
    connection.add_setting(NM.SettingIP4Config(
        method="auto", never_default=True, ignore_auto_dns=True, may_fail=False,
    ))
    connection.add_setting(NM.SettingIP6Config(method="disabled"))
    connection.verify()
    return connection


def dispatch():
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)


def call(start, finish, *args):
    """Run one asynchronous libnm operation while dispatching state changes."""
    results = []
    cancel = Gio.Cancellable()
    deadline = time.monotonic() + 30
    start(*args, cancel, lambda obj, result: results.append(result))
    try:
        while not results:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"NetworkManager timed out during {start.__name__}")
            dispatch()
            time.sleep(0.03)
        return finish(results[0])
    finally:
        if not results:
            cancel.cancel()


def adapter(interface):
    client = NM.Client.new(None)
    if not client.get_nm_running():
        raise RuntimeError("NetworkManager is not running")
    devices = [d for d in client.get_devices() if isinstance(d, NM.DeviceWifiP2P)]
    if not devices:
        raise RuntimeError("No Wi-Fi Direct device. Check nmcli device, iw list and the Wi-Fi backend.")
    if interface:
        devices = [d for d in devices if d.get_iface() == interface]
        if not devices:
            raise RuntimeError(f"No Wi-Fi Direct device named {interface}")
    if len(devices) != 1:
        raise RuntimeError("Select --interface from " + ", ".join(d.get_iface() for d in devices))
    device = devices[0]
    if device.get_state() != NM.DeviceState.DISCONNECTED:
        raise RuntimeError(f"{device.get_iface()} is {device.get_state().value_nick}. "
                           "Use an idle, managed P2P device.")
    return client, device


def discover(device, seconds, target=None):
    print(f"Searching on {device.get_iface()} for {seconds}s. Open Screen Mirroring on the TV.")
    options = GLib.Variant("a{sv}", {"timeout": GLib.Variant("i", seconds + 2)})
    call(device.start_find, device.start_find_finish, options)
    deadline = time.monotonic() + seconds
    try:
        while True:
            dispatch()
            peers = [p for p in device.get_peers() if p.get_hw_address()]
            if target:
                # Names can collide. Prefer a MAC match and wait for the whole
                # scan window before resolving a name to a single device.
                for peer in peers:
                    if peer.get_hw_address().casefold() == target.casefold():
                        return [peer]
            if time.monotonic() >= deadline:
                if not target:
                    return peers
                matches = [p for p in peers if (p.get_name() or "").casefold() == target.casefold()]
                if len(matches) > 1:
                    raise RuntimeError("Several peers have this name. Use the TV's MAC address.")
                return matches
            time.sleep(0.1)
    finally:
        call(device.stop_find, device.stop_find_finish)


def check_link(active):
    dispatch()
    if active.get_state() != NM.ActiveConnectionState.ACTIVATED:
        raise RuntimeError("Wi-Fi Direct link lost")


@contextmanager
def connect(client, device, peer):
    if device.get_active_connection():
        raise RuntimeError("P2P device is already in use")
    options = GLib.Variant("a{sv}", {
        "persist": GLib.Variant("s", "volatile"),
        "bind-activation": GLib.Variant("s", "dbus-client"),
    })
    print(f"Pairing with {peer.get_name()!r} ({peer.get_hw_address()}). Accept on the TV.")
    active, _ = call(client.add_and_activate_connection2,
                     client.add_and_activate_connection2_finish,
                     profile(peer.get_hw_address()), device, peer.get_path(), options)
    try:
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            dispatch()
            state = active.get_state()
            if state in (NM.ActiveConnectionState.DEACTIVATING, NM.ActiveConnectionState.DEACTIVATED):
                reason = device.get_state_reason().value_nick
                raise RuntimeError(f"Wi-Fi Direct failed ({reason}). Check pairing and DHCP.")
            config = active.get_ip4_config()
            if state == NM.ActiveConnectionState.ACTIVATED and config and config.get_addresses():
                addr = config.get_addresses()[0]
                local = IPv4Interface(f"{addr.get_address()}/{addr.get_prefix()}")
                print(f"Wi-Fi Direct ready on {device.get_ip_iface()} ({local})")
                yield local, lambda: check_link(active)
                return
            time.sleep(0.05)
        raise TimeoutError("Wi-Fi Direct timed out. Check TV approval, DHCP and dnsmasq.")
    finally:
        if active.get_state() != NM.ActiveConnectionState.DEACTIVATED:
            try:
                call(client.deactivate_connection_async, client.deactivate_connection_finish, active)
            except (GLib.Error, TimeoutError) as exc:
                # The TV can disband the group immediately after RTSP TEARDOWN,
                # before libnm receives the matching state change.
                already_down = isinstance(exc, GLib.Error) and exc.matches(
                    NM.manager_error_quark(), NM.ManagerError.CONNECTIONNOTACTIVE
                )
                if not already_down:
                    print(f"NetworkManager cleanup: {exc}", file=sys.stderr)
