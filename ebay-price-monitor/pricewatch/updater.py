"""Updates the app from its own web page.

Check: compares this build's revision (PRICEWATCH_REVISION, set when GitHub builds the image) with
the revision label of the newest image on GitHub's registry. Needs nothing extra.

Install: needs the Docker socket mounted at /var/run/docker.sock. The app pulls the new image, then
starts a short-lived helper container from it. The helper stops this container, starts a copy on
the new image with the same settings, ports, folders, networks and labels, and removes the old one.
If the copy does not stay up, the helper deletes it and starts the old container again.
"""

from __future__ import annotations

import http.client
import json
import os
import platform
import re
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

import requests

SOCKET = os.environ.get("PRICEWATCH_DOCKER_SOCKET", "/var/run/docker.sock")
DEFAULT_IMAGE = "ghcr.io/marshenmanhunter/pricewatch:latest"
REV_LABEL = "org.opencontainers.image.revision"
CHECK_EVERY = 6 * 3600
RESULT_FILE = "update-result.json"
# Run in the folder that holds docker-compose.yml. That folder differs per NAS, so the page names it separately.
SSH_COMMAND = "sudo docker compose pull && sudo docker compose up -d"

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


class UpdateError(Exception):
    pass


def current_revision() -> str:
    return os.environ.get("PRICEWATCH_REVISION", "").strip()


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def split_ref(ref: str) -> tuple[str, str, str]:
    """'ghcr.io/a/b:tag' -> ('ghcr.io', 'a/b', 'tag'). Digest-pinned refs raise."""
    if "@" in ref:
        raise UpdateError("the app is pinned to one exact image (an @sha256 reference), so it never updates")
    first, _, rest = ref.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, path = first, rest
    else:
        registry, path = "registry-1.docker.io", ref if "/" in ref else f"library/{ref}"
    if ":" in path.rsplit("/", 1)[-1]:
        name, tag = path.rsplit(":", 1)
    else:
        name, tag = path, "latest"
    return registry, name, tag


# --- what is the newest version? -------------------------------------------------------------------


def _arch() -> str:
    m = platform.machine().lower()
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(m, m)


def latest_info(ref: str = DEFAULT_IMAGE, session=None) -> dict:
    """Revision, build time and source repo of the newest image for this tag, read from the registry."""
    s = session or requests.Session()
    registry, name, tag = split_ref(ref)
    if registry != "ghcr.io":
        raise UpdateError(f"update checks only know GitHub's registry, not {registry}")
    tok = s.get("https://ghcr.io/token", params={"scope": f"repository:{name}:pull", "service": "ghcr.io"}, timeout=15)
    tok.raise_for_status()
    hdr = {"Authorization": f"Bearer {tok.json()['token']}", "Accept": ACCEPT}
    base = f"https://ghcr.io/v2/{name}"
    r = s.get(f"{base}/manifests/{tag}", headers=hdr, timeout=15)
    r.raise_for_status()
    digest = r.headers.get("Docker-Content-Digest", "")
    man = r.json()
    if "manifests" in man:  # multi-arch index: pick ours
        picks = [m for m in man["manifests"] if (m.get("platform") or {}).get("os") == "linux"]
        mine = [m for m in picks if m["platform"].get("architecture") == _arch()] or picks
        if not mine:
            raise UpdateError("the registry lists no Linux image")
        r = s.get(f"{base}/manifests/{mine[0]['digest']}", headers=hdr, timeout=15)
        r.raise_for_status()
        man = r.json()
    blob = s.get(f"{base}/blobs/{man['config']['digest']}", headers=hdr, timeout=30)
    blob.raise_for_status()
    labels = (blob.json().get("config") or {}).get("Labels") or {}
    return {
        "digest": digest,
        "revision": labels.get(REV_LABEL, ""),
        "created": labels.get("org.opencontainers.image.created", ""),
        "version": labels.get("org.opencontainers.image.version", ""),
        "source": labels.get("org.opencontainers.image.source", ""),
    }


def changes_between(source: str, old: str, new: str, session=None) -> list[str]:
    """First lines of the commits between two revisions, from GitHub. Empty if unknown."""
    m = re.match(r"https://github\.com/([^/]+/[^/]+?)(?:\.git)?/?$", source or "")
    if not (m and old and new):
        return []
    try:
        r = (session or requests).get(f"https://api.github.com/repos/{m.group(1)}/compare/{old}...{new}",
                                      headers={"Accept": "application/vnd.github+json"}, timeout=15)
        if r.status_code != 200:
            return []
        msgs = [c["commit"]["message"].split("\n", 1)[0] for c in r.json().get("commits", [])]
        return list(reversed(msgs))[:15]
    except (requests.RequestException, ValueError, KeyError):
        return []


# --- Docker Engine API over the unix socket ---------------------------------------------------------


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


class Docker:
    def __init__(self, path: str | None = None):
        self.path = path or SOCKET
        self.prefix = ""
        ver = self.call("GET", "/version")
        self.prefix = f"/v{ver['ApiVersion']}"

    @staticmethod
    def available(path: str | None = None) -> bool:
        return os.path.exists(path or SOCKET)

    def call(self, method: str, path: str, body=None, timeout: float = 60, ok=(200, 201, 204, 304)):
        conn = _UnixConnection(self.path, timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            headers = {"Content-Type": "application/json"} if data is not None else {}
            conn.request(method, self.prefix + path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        except OSError as exc:
            raise UpdateError(f"could not talk to Docker: {exc}") from None
        finally:
            conn.close()
        if resp.status not in ok:
            try:
                msg = json.loads(raw).get("message", raw.decode(errors="replace"))
            except ValueError:
                msg = raw.decode(errors="replace")
            raise UpdateError(f"Docker said {resp.status}: {msg.strip()}")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw.decode(errors="replace")

    def inspect(self, ref: str) -> dict:
        return self.call("GET", f"/containers/{quote(ref, safe='')}/json")

    def image(self, ref: str) -> dict:
        return self.call("GET", f"/images/{quote(ref, safe='')}/json")

    def pull(self, ref: str) -> None:
        _, _, tag = split_ref(ref)
        image = ref[: -len(tag) - 1] if ref.endswith(":" + tag) else ref
        out = self.call("POST", f"/images/create?{urlencode({'fromImage': image, 'tag': tag})}", timeout=900)
        text = out if isinstance(out, str) else json.dumps(out or "")
        for line in text.splitlines():
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("error"):
                raise UpdateError(f"download failed: {msg['error']}")


def own_container_id() -> str:
    """This container's id, from its hostname or its mount table."""
    try:
        text = Path("/proc/self/mountinfo").read_text()
        m = re.search(r"/containers/([0-9a-f]{64})/", text)
        if m:
            return m.group(1)
    except OSError:
        pass
    return os.environ.get("HOSTNAME", "")


# --- rebuilding a container on a new image ---------------------------------------------------------


def clone_spec(old: dict, old_image: dict, image_ref: str) -> tuple[dict, dict]:
    """Create-body for a copy of `old` on `image_ref`, plus extra networks to connect afterwards.

    Settings the old image supplied (its env defaults, labels, command, health check) are left out, so
    the new image's own values apply. Settings you gave the container are kept."""
    c = dict(old["Config"])
    ic = old_image.get("Config") or {}
    short = old["Id"][:12]
    if c.get("Hostname") == short:
        c.pop("Hostname")
    img_env = set(ic.get("Env") or [])
    # the build number and image labels always belong to the image, never to you
    c["Env"] = [e for e in c.get("Env") or [] if e not in img_env and not e.startswith("PRICEWATCH_REVISION=")]
    img_labels = ic.get("Labels") or {}
    c["Labels"] = {k: v for k, v in (c.get("Labels") or {}).items()
                   if img_labels.get(k) != v and not k.startswith("org.opencontainers.image.")}
    for k in ("Cmd", "Entrypoint", "WorkingDir", "User", "Healthcheck", "StopSignal", "Volumes", "OnBuild", "Shell"):
        if k in c and c[k] == ic.get(k):
            c.pop(k)
    if c.get("ExposedPorts"):
        c["ExposedPorts"] = {p: v for p, v in c["ExposedPorts"].items() if p not in (ic.get("ExposedPorts") or {})}
    c["Image"] = image_ref
    host = dict(old["HostConfig"])
    # keep anonymous volumes (a VOLUME with no folder given), or the copy would start empty
    binds = list(host.get("Binds") or [])
    taken = {b.split(":")[1] for b in binds if ":" in b} | {m.get("Target") for m in host.get("Mounts") or []}
    for m in old.get("Mounts") or []:
        if m.get("Type") == "volume" and m.get("Destination") not in taken and m.get("Name"):
            binds.append(f"{m['Name']}:{m['Destination']}" + ("" if m.get("RW", True) else ":ro"))
    host["Binds"] = binds or None
    c["HostConfig"] = host
    nets = (old.get("NetworkSettings") or {}).get("Networks") or {}
    mode = host.get("NetworkMode") or ""
    endpoints = {}
    for name, ep in nets.items():
        endpoints[name] = {k: v for k, v in {
            "Aliases": [a for a in (ep.get("Aliases") or []) if a not in (short, old["Id"])] or None,
            "IPAMConfig": ep.get("IPAMConfig"),
            "Links": ep.get("Links"),
            "DriverOpts": ep.get("DriverOpts"),
        }.items() if v}
    first = mode if mode in endpoints else next(iter(endpoints), None)
    extra = {}
    if first and not mode.startswith("container:") and mode not in ("host", "none"):
        c["NetworkingConfig"] = {"EndpointsConfig": {first: endpoints[first]}}
        extra = {n: e for n, e in endpoints.items() if n != first}
    return c, extra


def _write_result(data_dir: Path | None, result: dict) -> None:
    if not data_dir:
        return
    try:
        (data_dir / RESULT_FILE).write_text(json.dumps(result))
        with open(data_dir / "pricewatch.log", "a", encoding="utf-8") as fh:
            fh.write(f"[{_stamp()}] update: {result['message']}\n")
    except OSError:
        pass


IMAGE_KEYS = ("Env", "Labels", "Cmd", "Entrypoint", "WorkingDir", "User", "Healthcheck", "StopSignal",
              "Volumes", "OnBuild", "Shell", "ExposedPorts")


def run_helper(old_id: str, data_dir: str | None = None, settle_seconds: int = 20) -> int:
    """Runs inside the short-lived helper container: swap the app onto the new image."""
    out = Path(data_dir) if data_dir else None
    try:
        return _swap(old_id, out, settle_seconds)
    except Exception as exc:  # failed before anything changed: the old app is still running
        print(f"update failed: {exc}")
        _write_result(out, {"ok": False, "ts": time.time(), "message": f"update failed, nothing changed: {exc}"})
        return 1


def _swap(old_id: str, out: Path | None, settle_seconds: int) -> int:
    d = Docker()
    time.sleep(2)  # let the web page get its reply
    old = d.inspect(old_id)
    name = old["Name"].lstrip("/")
    ref = old["Config"]["Image"]
    # The old image's own settings. Newer Docker forgets an image once its tag moves to the new
    # download, so the app saves them before downloading and passes them in.
    saved = os.environ.get("PRICEWATCH_OLD_IMAGE_CONFIG")
    if saved:
        old_image = {"Config": json.loads(saved)}
    else:
        old_image = d.image(old["Image"])
    new_image = d.image(ref)
    spec, extra = clone_spec(old, old_image, ref)
    print(f"stopping {name}")
    d.call("POST", f"/containers/{old['Id']}/stop?t=30", timeout=60)
    d.call("POST", f"/containers/{old['Id']}/rename?{urlencode({'name': name + '-old'})}")
    new_id = None
    try:
        new_id = d.call("POST", f"/containers/create?{urlencode({'name': name})}", spec)["Id"]
        for net, ep in extra.items():
            d.call("POST", f"/networks/{quote(net, safe='')}/connect", {"Container": new_id, "EndpointConfig": ep})
        d.call("POST", f"/containers/{new_id}/start")
        deadline = time.time() + settle_seconds
        while time.time() < deadline:
            st = d.inspect(new_id)["State"]
            if not st.get("Running") or st.get("Restarting"):
                raise UpdateError(f"the new version stopped (exit code {st.get('ExitCode')})")
            time.sleep(2)
        d.call("DELETE", f"/containers/{old['Id']}?v=0")
        try:  # free the disk space the old version used
            d.call("DELETE", f"/images/{old['Image']}", ok=(200, 404, 409))
        except UpdateError:
            pass
        new_rev = ((new_image.get("Config") or {}).get("Labels") or {}).get(REV_LABEL, "")
        _write_result(out, {"ok": True, "ts": time.time(), "revision": new_rev,
                            "message": f"updated to build {new_rev[:7] or 'latest'}"})
        print("update done")
        return 0
    except Exception as exc:  # put the old app back no matter what went wrong
        print(f"update failed: {exc}. Restoring the old version.")
        if new_id:
            try:
                d.call("DELETE", f"/containers/{new_id}?force=1", ok=(204, 404))
            except UpdateError:
                pass
        d.call("POST", f"/containers/{old['Id']}/rename?{urlencode({'name': name})}")
        d.call("POST", f"/containers/{old['Id']}/start", ok=(204, 304))
        _write_result(out, {"ok": False, "ts": time.time(), "message": f"update failed, kept the old version: {exc}"})
        return 1


# --- the part the app runs -------------------------------------------------------------------------


class Updater:
    """Checks for updates every few hours, and installs them on request (or on its own if allowed)."""

    def __init__(self, svc):
        self.svc = svc
        self.lock = threading.Lock()
        self.info: dict | None = None
        self.checked_at: float | None = None
        self.error: str | None = None
        self.changes: list[str] = []
        self.installing = False
        self.install_started = 0.0
        self.install_error: str | None = None
        self._docker_cache: tuple[float, dict | None, str | None] = (0, None, None)

    # what Docker access do we have?
    def docker_status(self) -> tuple[dict | None, str | None]:
        """(own container inspect, None) when updates can install, else (None, reason)."""
        t, insp, why = self._docker_cache
        if time.time() - t < 60:
            return insp, why
        insp, why = None, None
        if not current_revision():
            why = "this copy was not installed from the published image"
        elif not Docker.available():
            why = "the app has no Docker access"
        else:
            try:
                insp = Docker().inspect(own_container_id() or "pricewatch")
            except UpdateError as exc:
                why = str(exc)
        self._docker_cache = (time.time(), insp, why)
        return insp, why

    def image_ref(self) -> str:
        insp, _ = self.docker_status()
        return os.environ.get("PRICEWATCH_IMAGE") or (insp["Config"]["Image"] if insp else DEFAULT_IMAGE)

    def available(self) -> bool:
        cur = current_revision()
        rev = (self.info or {}).get("revision")
        return bool(cur and rev and rev != cur)

    def check(self) -> dict:
        try:
            info = latest_info(self.image_ref())
            self.info, self.error = info, None
            self.changes = changes_between(info["source"], current_revision(), info["revision"]) if self.available() else []
        except (requests.RequestException, UpdateError, ValueError, KeyError) as exc:
            self.error = f"could not check for updates: {exc}"
        self.checked_at = time.time()
        return self.status()

    def last_result(self) -> dict | None:
        try:
            r = json.loads((self.svc.data_dir / RESULT_FILE).read_text())
        except (OSError, ValueError):
            return None
        return r if time.time() - r.get("ts", 0) < 7 * 86400 else None

    def status(self) -> dict:
        if self.installing:  # the helper reported back without replacing us, or never finished
            r = self.last_result()
            if r and r.get("ts", 0) >= self.install_started:
                self.installing = False
                self.install_error = None if r.get("ok") else r.get("message")
            elif time.time() - self.install_started > 300:
                self.installing = False
                self.install_error = "the update did not finish in 5 minutes. The old version kept running."
        insp, why = self.docker_status()
        cfg = self.svc.cfg
        return {
            "current": current_revision(),
            "latest": (self.info or {}).get("revision", ""),
            "latest_created": (self.info or {}).get("created", ""),
            "available": self.available(),
            "changes": self.changes,
            "checked_at": self.checked_at,
            "error": self.error,
            "can_install": insp is not None,
            "why_not": why,
            "ssh_command": SSH_COMMAND,
            "auto": bool(cfg and cfg.auto_update),
            "installing": self.installing,
            "install_error": self.install_error,
            "last_result": self.last_result(),
        }

    def install(self) -> None:
        with self.lock:
            if self.installing:
                raise UpdateError("an update is already running")
            self.installing, self.install_error, self.install_started = True, None, time.time()
        try:
            self._docker_cache = (0, None, None)
            insp, why = self.docker_status()
            if insp is None:
                raise UpdateError(why or "no Docker access")
            d = Docker()
            ref = insp["Config"]["Image"]
            split_ref(ref)  # refuses pinned images
            try:
                old_cfg = (d.image(insp["Image"]).get("Config") or {})
                old_cfg = {k: old_cfg.get(k) for k in IMAGE_KEYS if old_cfg.get(k) is not None}
            except UpdateError:
                old_cfg = {}  # clone_spec still drops the build number and image labels
            print(f"[{_stamp()}] update: downloading {ref}")
            local = os.environ.get("PRICEWATCH_UPDATE_FROM")  # tests only: a local image stands in for the download
            if local:
                _, name_, tag_ = split_ref(ref)
                d.call("POST", f"/images/{quote(local, safe='')}/tag?{urlencode({'repo': ref[: -len(tag_) - 1], 'tag': tag_})}")
            else:
                d.pull(ref)
            new = d.image(ref)
            if new["Id"] == insp["Image"]:
                self.info = {**(self.info or {}), "revision": current_revision()}
                raise UpdateError("already on the newest version")
            name = insp["Name"].lstrip("/") + "-updater"
            d.call("DELETE", f"/containers/{quote(name, safe='')}?force=1", ok=(204, 404))
            binds = []
            for m in insp.get("Mounts") or []:
                if m.get("Destination") == SOCKET:
                    binds.append(f"{m['Source']}:{SOCKET}")
                elif m.get("Destination") == str(self.svc.data_dir):
                    binds.append(f"{m['Name'] if m.get('Type') == 'volume' else m['Source']}:/data")
            if not any(b.endswith(":" + SOCKET) for b in binds):
                raise UpdateError("could not find how the Docker socket is mounted")
            cmd = ["python", "-m", "pricewatch", "update-helper", insp["Id"]]
            if any(b.endswith(":/data") for b in binds):
                cmd += ["--data", "/data"]
            helper = d.call("POST", f"/containers/create?{urlencode({'name': name})}", {
                "Image": new["Id"],
                "Cmd": cmd,
                "Env": ["PRICEWATCH_OLD_IMAGE_CONFIG=" + json.dumps(old_cfg)],
                "Labels": {"pricewatch.role": "updater"},
                "Healthcheck": {"Test": ["NONE"]},
                "HostConfig": {"Binds": binds, "AutoRemove": True, "NetworkMode": "none"},
            })
            print(f"[{_stamp()}] update: downloaded. Restarting on the new version, back in about a minute.")
            try:
                (self.svc.data_dir / RESULT_FILE).unlink()
            except OSError:
                pass
            d.call("POST", f"/containers/{helper['Id']}/start")
        except Exception as exc:
            self.install_error = str(exc)
            self.installing = False
            print(f"[{_stamp()}] update: {exc}")
            raise

    def run_forever(self, first_delay: float = 60) -> None:
        time.sleep(first_delay)
        while not self.svc.stopping:
            if current_revision():
                self.check()
                cfg = self.svc.cfg
                if self.available() and cfg and cfg.auto_update and self.docker_status()[0] is not None:
                    while self.svc.phase == "scanning" and not self.svc.stopping:
                        time.sleep(10)
                    try:
                        print(f"[{_stamp()}] update: installing on its own (Settings > Updates).")
                        self.install()
                    except UpdateError:
                        pass
            time.sleep(CHECK_EVERY)


def start(svc) -> Updater:
    u = Updater(svc)
    threading.Thread(target=u.run_forever, daemon=True, name="updater").start()
    return u
