"""Constants used by the MikroTik Extended component and platforms."""

from homeassistant.const import Platform

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.DEVICE_TRACKER,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.SELECT,
    Platform.UPDATE,
]

DOMAIN = "mikrotik_extended"
DEFAULT_NAME = "MikroTik Extended"
ATTRIBUTION = "Data provided by Mikrotik"

DEFAULT_ENCODING = "ISO-8859-1"
# Supported login methods: "plain" (RouterOS >=6.43) and "token" (legacy
# pre-6.43 challenge login). The name is mapped to a librouteros callable in
# mikrotikapi.py; keep the values in sync with that map.
DEFAULT_LOGIN_METHOD = "plain"

# Fallback codepage for free-text fields (comments, host names, SSIDs) that are
# not valid UTF-8. The API connection itself always reads bytes as latin-1
# (lossless); text is then re-interpreted as UTF-8 when possible, otherwise
# with this codepage. RouterOS stores such text as raw bytes in whatever
# encoding the writing client used, and does not report the encoding.
CONF_TEXT_ENCODING = "text_encoding"
DEFAULT_TEXT_ENCODING = "ISO-8859-1"
TEXT_ENCODING_OPTIONS = ["ISO-8859-1", "UTF-8", "Windows-1251", "KOI8-R"]

DEFAULT_HOST = "192.168.88.1"  # NOSONAR
DEFAULT_USERNAME = "admin"
DEFAULT_PORT = 0
DEFAULT_DEVICE_NAME = "Mikrotik"
DEFAULT_SSL = False
DEFAULT_VERIFY_SSL = False

CONF_SCAN_INTERVAL = "scan_interval"
DEFAULT_SCAN_INTERVAL = 30
CONF_TRACK_IFACE_CLIENTS = "track_iface_clients"
DEFAULT_TRACK_IFACE_CLIENTS = True
CONF_TRACK_HOSTS = "track_network_hosts"
DEFAULT_TRACK_HOSTS = False
CONF_TRACK_HOSTS_TIMEOUT = "track_network_hosts_timeout"
DEFAULT_TRACK_HOST_TIMEOUT = 180
CONF_TRACK_HOSTS_INTERVAL = "track_network_hosts_interval"
DEFAULT_TRACK_HOSTS_INTERVAL = 10
MIN_TRACK_HOSTS_INTERVAL = 5
CONF_TRACK_HOSTS_LOCAL_PORTS = "track_network_hosts_local_ports"
DEFAULT_TRACK_HOSTS_LOCAL_PORTS = False
MAX_TRACK_HOSTS_INTERVAL = 300

CONF_SENSOR_INTERFACES = "sensor_interfaces"
DEFAULT_SENSOR_INTERFACES = True
CONF_SENSOR_PORT_ERRORS = "sensor_port_errors"
DEFAULT_SENSOR_PORT_ERRORS = False
CONF_SENSOR_PORT_SWITCH = "sensor_port_switch"
DEFAULT_SENSOR_PORT_SWITCH = True
CONF_SENSOR_PORT_TRACKER = "sensor_port_tracker"
DEFAULT_SENSOR_PORT_TRACKER = True
CONF_SENSOR_PORT_TRAFFIC = "sensor_port_traffic"
DEFAULT_SENSOR_PORT_TRAFFIC = False
CONF_SENSOR_CLIENT_TRAFFIC = "sensor_client_traffic"
DEFAULT_SENSOR_CLIENT_TRAFFIC = False
CONF_SENSOR_CLIENT_CAPTIVE = "sensor_client_captive"
DEFAULT_SENSOR_CLIENT_CAPTIVE = False
CONF_SENSOR_SIMPLE_QUEUES = "sensor_simple_queues"
DEFAULT_SENSOR_SIMPLE_QUEUES = False
CONF_SENSOR_NAT = "sensor_nat"
DEFAULT_SENSOR_NAT = True
CONF_SENSOR_LTE = "sensor_lte"
DEFAULT_SENSOR_LTE = False
CONF_SENSOR_MANGLE = "sensor_mangle"
DEFAULT_SENSOR_MANGLE = True
CONF_SENSOR_ROUTING_RULES = "sensor_routing_rules"
DEFAULT_SENSOR_ROUTING_RULES = False
CONF_SENSOR_FILTER = "sensor_filter"
DEFAULT_SENSOR_FILTER = True
CONF_SENSOR_RAW = "sensor_raw"
DEFAULT_SENSOR_RAW = False
CONF_SENSOR_IPV6_FIREWALL = "sensor_ipv6_firewall"
DEFAULT_SENSOR_IPV6_FIREWALL = False
CONF_SENSOR_INTERFACE_LISTS = "sensor_interface_lists"
DEFAULT_SENSOR_INTERFACE_LISTS = False
CONF_SENSOR_ROUTES = "sensor_routes"
DEFAULT_SENSOR_ROUTES = False
CONF_SENSOR_WIREGUARD = "sensor_wireguard"
DEFAULT_SENSOR_WIREGUARD = False
CONF_SENSOR_CONTAINERS = "sensor_containers"
DEFAULT_SENSOR_CONTAINERS = False
CONF_SENSOR_PPP = "sensor_ppp"
DEFAULT_SENSOR_PPP = False
CONF_SENSOR_KIDCONTROL = "sensor_kidcontrol"
DEFAULT_SENSOR_KIDCONTROL = False
CONF_SENSOR_SCRIPTS = "sensor_scripts"
DEFAULT_SENSOR_SCRIPTS = True
CONF_SENSOR_ENVIRONMENT = "sensor_environment"
DEFAULT_SENSOR_ENVIRONMENT = False
CONF_SENSOR_NETWATCH_TRACKER = "sensor_netwatch_tracker"
DEFAULT_SENSOR_NETWATCH_TRACKER = True

TO_REDACT = {
    "ip-address",
    "client-ip-address",
    "address",
    "active-address",
    "mac-address",
    "active-mac-address",
    "orig-mac-address",
    "port-mac-address",
    "client-mac-address",
    "client-id",
    "active-client-id",
    "eeprom",
    "sfp-vendor-serial",
    "gateway",
    "dns-server",
    "wins-server",
    "ntp-server",
    "caps-manager",
    "serial-number",
    "from-addresses",
    "to-addresses",
    "to-address",
    "src-address",
    "dst-address",
    "username",
    "password",
    "caller-id",
    "target",
    "ssid",
    # The IP Cloud DDNS name is "<serial-number>.sn.mynetname.net": it repeats
    # the serial redacted above and resolves straight back to the public
    # address, which would undo masking it.
    "ddns-hostname",
    "back-to-home-vpn",
    # A single public address carries no diagnostic value worth the exposure,
    # so it is removed outright rather than partially masked.
    "public-address",
    # Not a secret, but a stable global identifier that would let separate
    # dumps and forum posts be tied to the same router.
    "public-key",
}
