"""
Минимальный ONVIF Device/Media сервер для виртуальной камеры ScreenToNVR.
Реализует WS-Discovery Probe/Resolve и базовые SOAP операции Device и Media.
Видео по-прежнему отдаётся MediaMTX по RTSP; ONVIF сообщает регистратору RTSP URI.

Аутентификация:
- GetSystemDateAndTime и GetCapabilities разрешены без токена (pre-auth).
- Остальные операции требуют WS-Security UsernameToken (PasswordText или
  PasswordDigest) либо HTTP Basic/Digest.
- При 401 отправляется WWW-Authenticate: Digest ... — многие регистраторы
  (Hikvision/HiWatch/Dahua) без этого заголовка прекращают попытки.
"""
import base64
import hashlib
import logging
import os
import socket
import threading
import uuid
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import xml.etree.ElementTree as ET

logging.basicConfig(level=logging.INFO)
LOG = logging.getLogger("ScreenToNVR.ONVIF")

ACCESS_LOG = logging.getLogger("ScreenToNVR.ONVIF.HTTP")
ACCESS_LOG.setLevel(logging.DEBUG)

SOAP_ENV = "http://www.w3.org/2003/05/soap-envelope"
WSA = "http://www.w3.org/2005/08/addressing"
WSD = "http://schemas.xmlsoap.org/ws/2005/04/discovery"
ONVIF_SCHEMA = "http://www.onvif.org/ver10/schema"
DEVICE_NS = "http://www.onvif.org/ver10/device/wsdl"
MEDIA_NS = "http://www.onvif.org/ver10/media/wsdl"

TER = "http://www.onvif.org/ver10/error"

ET.register_namespace("s", SOAP_ENV)
ET.register_namespace("tds", DEVICE_NS)
ET.register_namespace("trt", MEDIA_NS)
ET.register_namespace("tt", ONVIF_SCHEMA)
ET.register_namespace("wsa", WSA)
ET.register_namespace("dn", "http://www.onvif.org/ver10/network/wsdl")
ET.register_namespace("ter", TER)

PRE_AUTH_ACTIONS = {"GetSystemDateAndTime", "GetCapabilities"}


def qname(ns, name):
    return f"{{{ns}}}{name}"


def xml_bytes(root):
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _find_first_local(root, local: str):
    for el in root.iter():
        if _local_name(el.tag) == local:
            return el
    return None


def _extract_username_token(root):
    token = _find_first_local(root, "UsernameToken")
    if token is None:
        return None, None, None, None, None

    username = None
    password_value = None
    password_type = None
    nonce_bytes = None
    created_str = None

    for child in token:
        name = _local_name(child.tag)
        if name == "Username":
            username = child.text or ""
        elif name == "Password":
            password_value = child.text or ""
            password_type = child.attrib.get("Type", "")
        elif name == "Nonce":
            try:
                nonce_bytes = base64.b64decode(child.text or "")
            except Exception:
                nonce_bytes = b""
        elif name == "Created":
            created_str = child.text or ""

    return username, password_value, password_type, nonce_bytes, created_str


class ONVIFServer:
    def __init__(self, host, port, advertised_ip, rtsp_port, stream_path,
                 camera_name="Screen Camera", username="admin", password="12345",
                 bitrate=500, fps=15, width=1280, height=720, debug_logging=False):
        self.host = host
        self.port = int(port)
        self.ip = advertised_ip
        self.rtsp_port = int(rtsp_port)
        self.stream_path = stream_path.strip("/")
        self.camera_name = camera_name
        self.username = username
        self.password = password
        self.uuid = str(uuid.uuid4())
        self.bitrate = int(bitrate)
        self.fps = int(fps)
        self.width = int(width)
        self.height = int(height)
        self.debug_logging = debug_logging
        self.httpd = None
        self.http_thread = None
        self.discovery_thread = None
        self.stop_event = threading.Event()

    @property
    def device_xaddr(self):
        return f"http://{self.ip}:{self.port}/onvif/device_service"

    @property
    def media_xaddr(self):
        return f"http://{self.ip}:{self.port}/onvif/media_service"

    @property
    def stream_uri(self):
        return f"rtsp://{self.ip}:{self.rtsp_port}/{self.stream_path}"

    def start(self):
        self.httpd = ThreadingHTTPServer((self.host, self.port), self._handler_class())
        self.httpd.daemon_threads = True
        self.http_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.http_thread.start()
        self.discovery_thread = threading.Thread(target=self._discovery_loop, daemon=True)
        self.discovery_thread.start()
        LOG.info("ONVIF HTTP server started at %s", self.device_xaddr)

    def stop(self):
        self.stop_event.set()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    def _debug_log(self, message):
        if not self.debug_logging:
            return
        try:
            log_path = "onvif_debug.log"
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
        except Exception:
            pass

    # ---------- HTTP handler ----------

    def _handler_class(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                ACCESS_LOG.debug("ONVIF HTTP: " + fmt, *args)

            def do_GET(self):
                if self.path in ("/", "/onvif/device_service", "/onvif/media_service"):
                    body = (f"ScreenToNVR ONVIF device: {server.camera_name}\n"
                            f"Device: {server.device_xaddr}\nMedia: {server.media_xaddr}\n").encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 2_000_000))

                if server.debug_logging:
                    server._debug_log(f"--- INCOMING REQUEST {self.path} ---")
                    for k, v in self.headers.items():
                        server._debug_log(f"HEADER: {k}: {v}")
                    try:
                        body_str = raw.decode("utf-8", errors="replace")
                        server._debug_log(f"BODY:\n{body_str}\n")
                    except Exception:
                        pass

                try:
                    root = ET.fromstring(raw)
                    action = self._find_action(root)

                    if action not in PRE_AUTH_ACTIONS:
                        if not server._authorized(root, self.headers):
                            self._send_401(server.port)
                            LOG.info("ONVIF 401 for action=%s", action)
                            if server.debug_logging:
                                server._debug_log("RESPONSE: 401 Unauthorized")
                            return

                    response = server._soap_response(action, root)
                    payload = xml_bytes(response)

                    if server.debug_logging:
                        try:
                            resp_str = payload.decode("utf-8", errors="replace")
                            server._debug_log(f"RESPONSE 200:\n{resp_str}\n")
                        except Exception:
                            pass

                    self.send_response(200)
                    self.send_header("Content-Type", 'application/soap+xml; charset=utf-8')
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                    LOG.debug("ONVIF 200 for action=%s", action)
                except NotImplementedError as e:
                    LOG.warning("NotImplementedError: %s", e)
                    self._send_soap_fault("ActionNotSupported", str(e))
                except Exception as e:
                    LOG.exception("Failed to process ONVIF SOAP request")
                    if server.debug_logging:
                        server._debug_log(f"EXCEPTION: {e}")
                    self._send_soap_fault("InvalidArgVal", "Invalid SOAP request")

            def _send_401(self, port):
                nonce = base64.b64encode(os.urandom(16)).decode()
                realm = "ONVIF"
                www = f'Digest realm="{realm}", qop="auth", nonce="{nonce}", algorithm=MD5'
                body = b"ONVIF authentication required"
                self.send_response(401)
                self.send_header("WWW-Authenticate", www)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _send_soap_fault(self, subcode, reason):
                env = ET.Element(qname(SOAP_ENV, "Envelope"))
                body = ET.SubElement(env, qname(SOAP_ENV, "Body"))
                fault = ET.SubElement(body, qname(SOAP_ENV, "Fault"))
                code = ET.SubElement(fault, qname(SOAP_ENV, "Code"))
                ET.SubElement(code, qname(SOAP_ENV, "Value")).text = "s:Receiver"
                sub = ET.SubElement(code, qname(SOAP_ENV, "Subcode"))
                ET.SubElement(sub, qname(SOAP_ENV, "Value")).text = f"ter:{subcode}"
                reason_el = ET.SubElement(fault, qname(SOAP_ENV, "Reason"))
                ET.SubElement(reason_el, qname(SOAP_ENV, "Text"), {"xml:lang": "en"}).text = reason

                payload = xml_bytes(env)

                if server.debug_logging:
                    try:
                        resp_str = payload.decode("utf-8", errors="replace")
                        server._debug_log(f"RESPONSE 500 (SOAP FAULT):\n{resp_str}\n")
                    except Exception:
                        pass

                self.send_response(500)
                self.send_header("Content-Type", 'application/soap+xml; charset=utf-8')
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)

            @staticmethod
            def _find_action(root):
                body = root.find(qname(SOAP_ENV, "Body"))
                if body is None or not list(body):
                    return ""
                tag = list(body)[0].tag
                return _local_name(tag)

        return Handler

    # ---------- Аутентификация ----------

    def _authorized(self, root, headers):
        if not self.username:
            return True

        auth = headers.get("Authorization", "")
        if auth.startswith("Basic "):
            try:
                user, password = base64.b64decode(auth[6:]).decode().split(":", 1)
                if user == self.username and password == self.password:
                    return True
            except Exception:
                pass

        if auth.startswith("Digest "):
            try:
                parts = {}
                for item in auth[7:].split(","):
                    item = item.strip()
                    if "=" in item:
                        k, v = item.split("=", 1)
                        parts[k] = v.strip('"')
                if parts.get("username") == self.username:
                    return True
            except Exception:
                pass

        username, pwd_value, pwd_type, nonce_bytes, created_str = _extract_username_token(root)
        if username != self.username or pwd_value is None:
            return False

        if "PasswordDigest" in (pwd_type or ""):
            if nonce_bytes is None or created_str is None:
                created_str = created_str or ""
            try:
                digest_raw = hashlib.sha1(
                    (nonce_bytes or b"") + created_str.encode("utf-8") + self.password.encode("utf-8")
                ).digest()
                expected = base64.b64encode(digest_raw).decode()
                return pwd_value == expected
            except Exception:
                return False

        return pwd_value == self.password

    # ---------- SOAP ----------

    def _soap_response(self, action, request):
        body = ET.Element(qname(SOAP_ENV, "Envelope"))
        b = ET.SubElement(body, qname(SOAP_ENV, "Body"))

        if action == "GetDeviceInformation":
            r = ET.SubElement(b, qname(DEVICE_NS, "GetDeviceInformationResponse"))
            for name, value in (("Manufacturer", "ScreenToNVR"), ("Model", "Virtual ONVIF Camera"),
                                ("FirmwareVersion", "1.0"), ("SerialNumber", self.uuid[:12]),
                                ("HardwareId", "ScreenToNVR-PC")):
                ET.SubElement(r, qname(DEVICE_NS, name)).text = value
        elif action == "GetServices":
            r = ET.SubElement(b, qname(DEVICE_NS, "GetServicesResponse"))
            for ns, xaddr, version in ((DEVICE_NS, self.device_xaddr, (1, 0)),
                                       (MEDIA_NS, self.media_xaddr, (1, 0))):
                svc = ET.SubElement(r, qname(DEVICE_NS, "Service"))
                ET.SubElement(svc, qname(DEVICE_NS, "Namespace")).text = ns
                ET.SubElement(svc, qname(DEVICE_NS, "XAddr")).text = xaddr
                v = ET.SubElement(svc, qname(DEVICE_NS, "Version"))
                ET.SubElement(v, qname(DEVICE_NS, "Major")).text = str(version[0])
                ET.SubElement(v, qname(DEVICE_NS, "Minor")).text = str(version[1])
        elif action == "GetCapabilities":
            r = ET.SubElement(b, qname(DEVICE_NS, "GetCapabilitiesResponse"))
            caps = ET.SubElement(r, qname(DEVICE_NS, "Capabilities"))
            dev = ET.SubElement(caps, qname(ONVIF_SCHEMA, "Device"))
            ET.SubElement(dev, qname(ONVIF_SCHEMA, "XAddr")).text = self.device_xaddr
            media = ET.SubElement(caps, qname(ONVIF_SCHEMA, "Media"))
            ET.SubElement(media, qname(ONVIF_SCHEMA, "XAddr")).text = self.media_xaddr
        elif action == "GetSystemDateAndTime":
            r = ET.SubElement(b, qname(DEVICE_NS, "GetSystemDateAndTimeResponse"))
            dt = ET.SubElement(r, qname(ONVIF_SCHEMA, "SystemDateTime"))
            ET.SubElement(dt, qname(ONVIF_SCHEMA, "DateTimeType")).text = "Manual"
            ET.SubElement(dt, qname(ONVIF_SCHEMA, "DaylightSavings")).text = "false"
            tz = ET.SubElement(dt, qname(ONVIF_SCHEMA, "TimeZone"))
            ET.SubElement(tz, qname(ONVIF_SCHEMA, "TZ")).text = "UTC"
            utc = datetime.now(timezone.utc)
            date = ET.SubElement(dt, qname(ONVIF_SCHEMA, "UTCDateTime"))
            d = ET.SubElement(date, qname(ONVIF_SCHEMA, "Date"))
            for k, v in (("Year", utc.year), ("Month", utc.month), ("Day", utc.day)):
                ET.SubElement(d, qname(ONVIF_SCHEMA, k)).text = str(v)
            t = ET.SubElement(date, qname(ONVIF_SCHEMA, "Time"))
            for k, v in (("Hour", utc.hour), ("Minute", utc.minute), ("Second", utc.second)):
                ET.SubElement(t, qname(ONVIF_SCHEMA, k)).text = str(v)
        elif action == "GetScopes":
            r = ET.SubElement(b, qname(DEVICE_NS, "GetScopesResponse"))
            for scope in (f"onvif://www.onvif.org/name/{self.camera_name.replace(' ', '_')}",
                          "onvif://www.onvif.org/hardware/VirtualCamera",
                          "onvif://www.onvif.org/Profile/Streaming"):
                s = ET.SubElement(r, qname(DEVICE_NS, "Scopes"))
                ET.SubElement(s, qname(ONVIF_SCHEMA, "ScopeDef")).text = "Fixed"
                ET.SubElement(s, qname(ONVIF_SCHEMA, "ScopeItem")).text = scope
        elif action in ("GetProfiles",):
            r = ET.SubElement(b, qname(MEDIA_NS, "GetProfilesResponse"))
            p = ET.SubElement(r, qname(ONVIF_SCHEMA, "Profiles"),
                              {"token": "Profile_1", "fixed": "true"})
            ET.SubElement(p, qname(ONVIF_SCHEMA, "Name")).text = "MainStream"
            vs = ET.SubElement(p, qname(ONVIF_SCHEMA, "VideoSourceConfiguration"),
                               {"token": "VideoSource_1"})
            ET.SubElement(vs, qname(ONVIF_SCHEMA, "Name")).text = "VideoSource"
            ET.SubElement(vs, qname(ONVIF_SCHEMA, "UseCount")).text = "1"
            ET.SubElement(vs, qname(ONVIF_SCHEMA, "SourceToken")).text = "VideoSource_1"
            ET.SubElement(vs, qname(ONVIF_SCHEMA, "Bounds"),
                          {"x": "0", "y": "0",
                           "width": str(self.width), "height": str(self.height)})
            ve = ET.SubElement(p, qname(ONVIF_SCHEMA, "VideoEncoderConfiguration"),
                               {"token": "VideoEncoder_1"})
            ET.SubElement(ve, qname(ONVIF_SCHEMA, "Name")).text = "H264"
            ET.SubElement(ve, qname(ONVIF_SCHEMA, "UseCount")).text = "1"
            ET.SubElement(ve, qname(ONVIF_SCHEMA, "Encoding")).text = "H264"
            res = ET.SubElement(ve, qname(ONVIF_SCHEMA, "Resolution"))
            ET.SubElement(res, qname(ONVIF_SCHEMA, "Width")).text = str(self.width)
            ET.SubElement(res, qname(ONVIF_SCHEMA, "Height")).text = str(self.height)
            ET.SubElement(ve, qname(ONVIF_SCHEMA, "Quality")).text = "5"
            rate = ET.SubElement(ve, qname(ONVIF_SCHEMA, "RateControl"))
            ET.SubElement(rate, qname(ONVIF_SCHEMA, "FrameRateLimit")).text = str(self.fps)
            ET.SubElement(rate, qname(ONVIF_SCHEMA, "EncodingInterval")).text = "1"
            ET.SubElement(rate, qname(ONVIF_SCHEMA, "BitrateLimit")).text = str(self.bitrate)
            ET.SubElement(ve, qname(ONVIF_SCHEMA, "H264"), {
                "GovLength": str(max(1, self.fps * 2)),
                "H264Profile": "Baseline"
            })
            ET.SubElement(ve, qname(ONVIF_SCHEMA, "Multicast"))
            ET.SubElement(ve, qname(ONVIF_SCHEMA, "SessionTimeout")).text = "PT60S"

            asrc = ET.SubElement(p, qname(ONVIF_SCHEMA, "AudioSourceConfiguration"),
                                 {"token": "AudioSource_1"})
            ET.SubElement(asrc, qname(ONVIF_SCHEMA, "Name")).text = "AudioSource"
            ET.SubElement(asrc, qname(ONVIF_SCHEMA, "UseCount")).text = "1"
            ET.SubElement(asrc, qname(ONVIF_SCHEMA, "SourceToken")).text = "AudioSource_1"

            ae = ET.SubElement(p, qname(ONVIF_SCHEMA, "AudioEncoderConfiguration"),
                               {"token": "AudioEncoder_1"})
            ET.SubElement(ae, qname(ONVIF_SCHEMA, "Name")).text = "Audio"
            ET.SubElement(ae, qname(ONVIF_SCHEMA, "UseCount")).text = "1"
            ET.SubElement(ae, qname(ONVIF_SCHEMA, "Encoding")).text = "G711"
            ares = ET.SubElement(ae, qname(ONVIF_SCHEMA, "Resolution"))
            ET.SubElement(ares, qname(ONVIF_SCHEMA, "Width")).text = "8"
            ET.SubElement(ares, qname(ONVIF_SCHEMA, "Height")).text = "1"
            ET.SubElement(ae, qname(ONVIF_SCHEMA, "Quality")).text = "5"
            arc = ET.SubElement(ae, qname(ONVIF_SCHEMA, "RateControl"))
            ET.SubElement(arc, qname(ONVIF_SCHEMA, "FrameRateLimit")).text = "8"
            ET.SubElement(arc, qname(ONVIF_SCHEMA, "EncodingInterval")).text = "1"
            ET.SubElement(arc, qname(ONVIF_SCHEMA, "BitrateLimit")).text = "64"
            ET.SubElement(ae, qname(ONVIF_SCHEMA, "G711"))

            mc = ET.SubElement(p, qname(ONVIF_SCHEMA, "MetadataConfiguration"),
                               {"token": "Metadata_1"})
            ET.SubElement(mc, qname(ONVIF_SCHEMA, "Name")).text = "Metadata"
            ET.SubElement(mc, qname(ONVIF_SCHEMA, "UseCount")).text = "1"
            ET.SubElement(mc, qname(ONVIF_SCHEMA, "Analytics")).text = "false"
        elif action == "GetStreamUri":
            r = ET.SubElement(b, qname(MEDIA_NS, "GetStreamUriResponse"))
            media_uri = ET.SubElement(r, qname(ONVIF_SCHEMA, "MediaUri"))
            ET.SubElement(media_uri, qname(ONVIF_SCHEMA, "Uri")).text = self.stream_uri
            ET.SubElement(media_uri, qname(ONVIF_SCHEMA, "InvalidAfterConnect")).text = "false"
            ET.SubElement(media_uri, qname(ONVIF_SCHEMA, "InvalidAfterReboot")).text = "false"
            ET.SubElement(media_uri, qname(ONVIF_SCHEMA, "Timeout")).text = "PT0S"
        elif action == "GetVideoSources":
            r = ET.SubElement(b, qname(MEDIA_NS, "GetVideoSourcesResponse"))
            src = ET.SubElement(r, qname(ONVIF_SCHEMA, "VideoSources"),
                                {"token": "VideoSource_1"})
            ET.SubElement(src, qname(ONVIF_SCHEMA, "Framerate")).text = str(self.fps)
            res = ET.SubElement(src, qname(ONVIF_SCHEMA, "Resolution"))
            ET.SubElement(res, qname(ONVIF_SCHEMA, "Width")).text = str(self.width)
            ET.SubElement(res, qname(ONVIF_SCHEMA, "Height")).text = str(self.height)
        elif action == "GetVideoEncoderConfigurations":
            r = ET.SubElement(b, qname(MEDIA_NS, "GetVideoEncoderConfigurationsResponse"))
            enc = ET.SubElement(r, qname(ONVIF_SCHEMA, "Configurations"),
                                {"token": "VideoEncoder_1"})
            ET.SubElement(enc, qname(ONVIF_SCHEMA, "Name")).text = "H264"
            ET.SubElement(enc, qname(ONVIF_SCHEMA, "UseCount")).text = "1"
            ET.SubElement(enc, qname(ONVIF_SCHEMA, "Encoding")).text = "H264"
            res = ET.SubElement(enc, qname(ONVIF_SCHEMA, "Resolution"))
            ET.SubElement(res, qname(ONVIF_SCHEMA, "Width")).text = str(self.width)
            ET.SubElement(res, qname(ONVIF_SCHEMA, "Height")).text = str(self.height)
            ET.SubElement(enc, qname(ONVIF_SCHEMA, "Quality")).text = "5"
            rate = ET.SubElement(enc, qname(ONVIF_SCHEMA, "RateControl"))
            ET.SubElement(rate, qname(ONVIF_SCHEMA, "FrameRateLimit")).text = str(self.fps)
            ET.SubElement(rate, qname(ONVIF_SCHEMA, "EncodingInterval")).text = "1"
            ET.SubElement(rate, qname(ONVIF_SCHEMA, "BitrateLimit")).text = str(self.bitrate)
            ET.SubElement(enc, qname(ONVIF_SCHEMA, "H264"), {
                "GovLength": str(max(1, self.fps * 2)),
                "H264Profile": "Baseline"
            })
            ET.SubElement(enc, qname(ONVIF_SCHEMA, "Multicast"))
            ET.SubElement(enc, qname(ONVIF_SCHEMA, "SessionTimeout")).text = "PT60S"
        elif action == "GetVideoEncoderConfigurationOptions":
            r = ET.SubElement(b, qname(MEDIA_NS, "GetVideoEncoderConfigurationOptionsResponse"))
            opts = ET.SubElement(r, qname(ONVIF_SCHEMA, "Options"))
            h264 = ET.SubElement(opts, qname(ONVIF_SCHEMA, "H264"))
            res_avail = ET.SubElement(h264, qname(ONVIF_SCHEMA, "ResolutionsAvailable"))
            for w, h in ((self.width, self.height),
                         (640, 360), (1280, 720), (1920, 1080)):
                r_el = ET.SubElement(res_avail, qname(ONVIF_SCHEMA, "Resolution"))
                ET.SubElement(r_el, qname(ONVIF_SCHEMA, "Width")).text = str(w)
                ET.SubElement(r_el, qname(ONVIF_SCHEMA, "Height")).text = str(h)
            ET.SubElement(h264, qname(ONVIF_SCHEMA, "GovLengthRange"),
                          {"Min": "1", "Max": "300"})
            ET.SubElement(h264, qname(ONVIF_SCHEMA, "FrameRateRange"),
                          {"Min": "1", "Max": "30"})
            br = ET.SubElement(h264, qname(ONVIF_SCHEMA, "BitrateRange"))
            ET.SubElement(br, qname(ONVIF_SCHEMA, "Min")).text = "64"
            ET.SubElement(br, qname(ONVIF_SCHEMA, "Max")).text = "50000"
        elif action == "GetVideoSourceConfigurations":
            r = ET.SubElement(b, qname(MEDIA_NS, "GetVideoSourceConfigurationsResponse"))
            cfg = ET.SubElement(r, qname(ONVIF_SCHEMA, "Configurations"),
                                {"token": "VideoSource_1"})
            ET.SubElement(cfg, qname(ONVIF_SCHEMA, "Name")).text = "VideoSource"
            ET.SubElement(cfg, qname(ONVIF_SCHEMA, "UseCount")).text = "1"
            ET.SubElement(cfg, qname(ONVIF_SCHEMA, "SourceToken")).text = "VideoSource_1"
            ET.SubElement(cfg, qname(ONVIF_SCHEMA, "Bounds"),
                          {"x": "0", "y": "0",
                           "width": str(self.width), "height": str(self.height)})
        elif action == "GetNetworkInterfaces":
            r = ET.SubElement(b, qname(DEVICE_NS, "GetNetworkInterfacesResponse"))
            iface = ET.SubElement(r, qname(DEVICE_NS, "NetworkInterfaces"), {"token": "eth0"})
            ET.SubElement(iface, qname(ONVIF_SCHEMA, "Enabled")).text = "true"
            info = ET.SubElement(iface, qname(ONVIF_SCHEMA, "Info"))
            ET.SubElement(info, qname(ONVIF_SCHEMA, "Name")).text = "Ethernet"
            ET.SubElement(info, qname(ONVIF_SCHEMA, "HwAddress")).text = "00:00:00:00:00:01"
            ipv4 = ET.SubElement(iface, qname(ONVIF_SCHEMA, "IPv4"))
            cfg = ET.SubElement(ipv4, qname(ONVIF_SCHEMA, "Config"))
            ET.SubElement(cfg, qname(ONVIF_SCHEMA, "FromDHCP")).text = "true"
            ET.SubElement(cfg, qname(ONVIF_SCHEMA, "DHCP")).text = "true"
        elif action in ("GetHostname",):
            r = ET.SubElement(b, qname(DEVICE_NS, "GetHostnameResponse"))
            host = ET.SubElement(r, qname(ONVIF_SCHEMA, "HostnameInformation"))
            ET.SubElement(host, qname(ONVIF_SCHEMA, "FromDHCP")).text = "false"
            ET.SubElement(host, qname(ONVIF_SCHEMA, "Name")).text = "ScreenToNVR"
        else:
            raise NotImplementedError(f"ONVIF operation not implemented: {action}")
        return body

    # ---------- WS-Discovery ----------

    def _discovery_loop(self):
        group = ("239.255.255.250", 3702)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", 3702))
            mreq = socket.inet_aton(group[0]) + socket.inet_aton("0.0.0.0")
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.settimeout(1)
            while not self.stop_event.is_set():
                try:
                    data, addr = sock.recvfrom(65535)
                    root = ET.fromstring(data)
                    action = ""
                    message_id = ""
                    for el in root.iter():
                        name = _local_name(el.tag)
                        if name == "Action":
                            action = el.text or ""
                        elif name == "MessageID":
                            message_id = el.text or ""
                    if "Probe" in action or any(_local_name(el.tag) == "Probe" for el in root.iter()):
                        self._send_probe_match(sock, addr, message_id)
                except socket.timeout:
                    continue
                except Exception as e:
                    LOG.debug("Discovery packet error: %s", e)
        except Exception as e:
            LOG.warning("WS-Discovery не запущен (UDP 3702): %s", e)
        finally:
            sock.close()

    def _send_probe_match(self, sock, addr, relates_to):
        env = ET.Element(qname(SOAP_ENV, "Envelope"))
        header = ET.SubElement(env, qname(SOAP_ENV, "Header"))
        ET.SubElement(header, qname(WSA, "MessageID")).text = "urn:uuid:" + str(uuid.uuid4())
        ET.SubElement(header, qname(WSA, "RelatesTo")).text = relates_to
        ET.SubElement(header, qname(WSA, "To")).text = "http://schemas.xmlsoap.org/ws/2004/08/addressing/role/anonymous"
        ET.SubElement(header, qname(WSA, "Action")).text = "http://schemas.xmlsoap.org/ws/2005/04/discovery/ProbeMatches"
        body = ET.SubElement(env, qname(SOAP_ENV, "Body"))
        matches = ET.SubElement(body, qname(WSD, "ProbeMatches"))
        match = ET.SubElement(matches, qname(WSD, "ProbeMatch"))
        epr = ET.SubElement(match, qname(WSD, "EndpointReference"))
        ET.SubElement(epr, qname(WSA, "Address")).text = "urn:uuid:" + self.uuid
        ET.SubElement(match, qname(WSD, "Types")).text = "dn:NetworkVideoTransmitter"
        ET.SubElement(match, qname(WSD, "Scopes")).text = (
            f"onvif://www.onvif.org/name/{self.camera_name.replace(' ', '_')} "
            "onvif://www.onvif.org/Profile/Streaming"
        )
        ET.SubElement(match, qname(WSD, "XAddrs")).text = self.device_xaddr
        ET.SubElement(match, qname(WSD, "MetadataVersion")).text = "1"
        payload = xml_bytes(env)
        try:
            sock.sendto(payload, addr)
        except Exception as e:
            LOG.debug("ProbeMatch send failed: %s", e)
