"""Find Chromecast receivers on the LAN through Avahi's D-Bus API."""

from dataclasses import dataclass

from gi.repository import Gio, GLib

AVAHI = "org.freedesktop.Avahi"
SERVICE = "_googlecast._tcp"
ANY_INTERFACE = -1
IPV4 = 0
VIDEO_OUT = 1  # Bit 0 of the "ca" TXT record. Speakers leave it clear.


@dataclass(frozen=True)
class Chromecast:
    name: str
    host: str
    port: int
    id: str = ""
    model: str = ""


def receiver(service, host, port, txt):
    """Build a receiver from a resolved service, or None if it has no screen."""
    fields = {}
    for item in txt:
        key, _, value = bytes(item).decode("utf-8", "replace").partition("=")
        fields[key] = value
    capabilities = fields.get("ca", "")
    if capabilities.isdecimal() and not int(capabilities) & VIDEO_OUT:
        return None
    return Chromecast(fields.get("fn") or service, host, port,
                      fields.get("id", ""), fields.get("md", ""))


class Browser:
    """Collect receivers while the caller dispatches the default GLib context."""

    def __init__(self):
        self.found = {}
        self.cancel = Gio.Cancellable()
        self.path = None
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM)
        # Subscribe before creating the browser, which reports cached services at once.
        self.subscription = self.bus.signal_subscribe(
            AVAHI, AVAHI + ".ServiceBrowser", None, None, None,
            Gio.DBusSignalFlags.NONE, self.changed)
        try:
            self.path = self.bus.call_sync(
                AVAHI, "/", AVAHI + ".Server", "ServiceBrowserNew",
                GLib.Variant("(iissu)", (ANY_INTERFACE, IPV4, SERVICE, "local", 0)),
                GLib.VariantType("(o)"), Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
        except GLib.Error:
            self.close()
            raise

    def changed(self, _bus, _sender, path, _interface, signal, params):
        if signal not in ("ItemNew", "ItemRemove") or (self.path and path != self.path):
            return
        interface, protocol, name, kind, domain, _flags = params.unpack()
        if kind != SERVICE:
            return
        key = interface, name
        if signal == "ItemRemove":
            self.found.pop(key, None)
            return
        self.bus.call(
            AVAHI, "/", AVAHI + ".Server", "ResolveService",
            GLib.Variant("(iisssiu)", (interface, protocol, name, kind, domain, IPV4, 0)),
            None, Gio.DBusCallFlags.NONE, 5000, self.cancel, self.resolved, key)

    def resolved(self, bus, result, key):
        try:
            reply = bus.call_finish(result).unpack()
        except GLib.Error:
            return  # The receiver left or did not answer.
        found = receiver(reply[2], reply[7], reply[8], reply[9])
        if found:
            self.found[key] = found

    def receivers(self):
        # A receiver reachable over several interfaces appears once per interface.
        unique = {(item.id or item.name, item.host): item for item in self.found.values()}
        return sorted(unique.values(), key=lambda item: (item.name.casefold(), item.host))

    def close(self):
        self.cancel.cancel()
        self.bus.signal_unsubscribe(self.subscription)
        if self.path:
            try:
                self.bus.call_sync(AVAHI, self.path, AVAHI + ".ServiceBrowser", "Free",
                                   None, None, Gio.DBusCallFlags.NONE, 2000, None)
            except GLib.Error:
                pass
