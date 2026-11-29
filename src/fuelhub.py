#!/usr/bin/env python3
"""
fuelhub.py - REBUILT Fuel hub counter for Raspberry Pi. Emulates the Allen-Bradley PLC that
Cheesy Arena (main branch, plc/plc.go) talks to over Modbus TCP, so Cheesy Arena needs NO changes.

Register map = plc/plc.go of Cheesy Arena main, commit 4ceffb5 (re-verified 2026-11-17). Cheesy Arena polls ONE
address every 100 ms:
  FC2 read 28 discrete inputs from 0 | FC3 read 11 holding registers from 0 | FC15 write 13 coils from 0

Two Pis, one PLC address:
  SERVER Pi (IP 10.0.100.40) serves Modbus for both hubs.  --serve --alliance red --peer <blue Pi ip>
  PEER   Pi (IP 10.0.100.41) counts its hub and sends UDP updates.  --alliance blue --peer <server ip>

Bench test (no Pi): python3 fuelhub.py --serve --alliance red --simulate --port 5020
"""
import argparse
import json
import logging
import os
import random
import socket
import socketserver
import struct
import sys
import threading
import time

log = logging.getLogger("fuelhub")

PROTO = 1  # hub<->hub UDP protocol version; bump when the message format changes
STATUS_PATH = "/run/fuelhub/status.json"  # tmpfs: no SD wear. Read by the OTA updater and selfcheck.


def _read_version():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")) as f:
            return f.read().strip() or "dev"
    except OSError:
        return "dev"


VERSION = _read_version()

# ---- plc/plc.go map (index = iota order in the source) ----
N_DI, N_HR, N_COIL = 28, 11, 13
DI_ESTOP_FIRST, DI_ESTOP_LAST = 0, 12  # fieldEStop + 6 x (EStop, AStop): INVERTED, false = pressed
DI_CONNECTED_FIRST, DI_FTA_READY = 13, 19  # redConnected1..blueConnected3 = 13..18, ftaReady = 19
DI_HUB_SENSOR = {"red": 20, "blue": 24}  # redHubSensor1..4 = 20..23, blueHubSensor1..4 = 24..27
HR_FIELD_IO = 0
HR_TOTAL = {"red": 1, "blue": 2}
HR_COUNT = {"red": 3, "blue": 7}  # 4 per-sensor counts each
COIL_HEARTBEAT, COIL_MATCH_RESET = 0, 1  # coils 11/12 = hub lights (ignored)
COIL_HUB_MOTOR = {"red": 9, "blue": 10}

CFG = {
    "pins_bcm": [5, 6, 13, 19],  # physical pins 29, 31, 33, 35
    "active_high": False,  # module OUT idles high, pulls low on detection (VERIFY on bench)
    "pull_up": True,  # opto OUT is open-collector with no pull-up of its own: without this the pins
                      # sit low and never count (bench-measured on the red hub, 2026-11-29)
    "debounce_s": 0.002,
    "refractory_s": 0.030,
    "motor_pin_bcm": 23,  # physical pin 16 -> motor relay/driver input
    "motor_active_high": True,  # True = pin goes HIGH to run the motor (VERIFY with the relay module)
    "motor_timeout_s": 1.0,  # fail-safe: motor off if no fresh command (Cheesy Arena / server) for this long
    "modbus_port": 502,  # 502 needs root or CAP_NET_BIND_SERVICE
    "udp_port": 5021,
    "estops_ok": 1,  # 1 = not pressed (inverted inputs). If 0, Cheesy Arena sees E-STOP ACTIVE
    "stations_connected": 1,  # display only (field monitor / team sign)
    "fta_ready": 1,  # only checked if Settings "FTA ready switch" = Required; later: real dead-man button
    # Bits 0-3 (redDs, blueDs, redIoLink, blueIoLink) are REQUIRED to start a match.
    # Bit 4 (ftaReadyConnectedBit, new in 4ceffb5) only drives the FTA badge on the match play page.
    "field_io_connection": 0x001F,
}
ALLIANCES = ("red", "blue")


class Store:
    def __init__(self, cfg, local):
        self.cfg, self.local = cfg, local
        self.remote = "blue" if local == "red" else "red"
        self.lock = threading.Lock()
        self.counts = {a: [0] * 4 for a in ALLIANCES}
        self.sensors = {a: [0] * 4 for a in ALLIANCES}
        self.last_pulse = [0.0] * 4
        self.coils = [0] * N_COIL
        self.epoch = 0
        self.on_reset = None  # callback(epoch) so the server can tell the peer
        self.last_activity = None  # monotonic time of the last counted pulse (either hub)
        self.coil_ts = None  # monotonic time of the last Modbus coil write (server)
        self.motor_cmd, self.motor_cmd_ts = 0, None  # last motor command from the server (peer)
        self._warned_proto = False

    # -- local sensor events --
    def pulse(self, ch, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            if now - self.last_pulse[ch] < self.cfg["refractory_s"]:
                return False
            self.last_pulse[ch] = now
            self.counts[self.local][ch] = (self.counts[self.local][ch] + 1) & 0xFFFF
            self.last_activity = time.monotonic()
            return True

    def set_sensor(self, ch, level):
        with self.lock:
            self.sensors[self.local][ch] = 1 if level else 0

    # -- remote hub data (server side) --
    def apply_remote(self, msg):
        with self.lock:
            if msg.get("proto", PROTO) != PROTO:
                if not self._warned_proto:
                    log.warning("peer speaks UDP protocol %s, we speak %s: update both Pis", msg.get("proto"), PROTO)
                    self._warned_proto = True
                return False
            if msg.get("epoch") != self.epoch:
                return False  # stale update from before the last reset
            new = [int(c) & 0xFFFF for c in msg["counts"]][:4]
            if new != self.counts[self.remote]:
                self.last_activity = time.monotonic()
            self.counts[self.remote] = new
            self.sensors[self.remote] = [1 if s else 0 for s in msg["sensors"]][:4]
            return True

    # -- hub motor --
    def _fresh(self, ts, now):
        return ts is not None and now - ts < self.cfg["motor_timeout_s"]

    def coil_motor(self, alliance, now=None):
        """Server: motor state Cheesy Arena wants for a hub; off if it stopped writing coils."""
        now = time.monotonic() if now is None else now
        with self.lock:
            return 1 if self._fresh(self.coil_ts, now) and self.coils[COIL_HUB_MOTOR[alliance]] else 0

    def set_motor_cmd(self, on, now=None):
        """Peer: motor command relayed by the server."""
        with self.lock:
            self.motor_cmd = 1 if on else 0
            self.motor_cmd_ts = time.monotonic() if now is None else now

    def peer_motor(self, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            return self.motor_cmd if self._fresh(self.motor_cmd_ts, now) else 0

    def status(self, role):
        with self.lock:
            age = None if self.last_activity is None else round(time.monotonic() - self.last_activity, 1)
            return {"version": VERSION, "proto": PROTO, "role": role, "alliance": self.local,
                    "epoch": self.epoch, "counts": {a: list(c) for a, c in self.counts.items()},
                    "last_activity_age_s": age, "ts": time.time()}

    def reset(self, epoch=None):
        with self.lock:
            self.counts = {a: [0] * 4 for a in ALLIANCES}
            self.epoch = self.epoch + 1 if epoch is None else epoch
            ep = self.epoch
        log.info("counters reset (epoch %d)", ep)
        return ep

    def write_coil(self, addr, val):  # lock held by caller
        was = self.coils[addr]
        self.coils[addr] = 1 if val else 0
        return addr == COIL_MATCH_RESET and val and not was  # rising edge only

    # -- Modbus views (lock held by caller) --
    def discrete_inputs(self):
        c = self.cfg
        di = [0] * N_DI
        for i in range(DI_ESTOP_FIRST, DI_ESTOP_LAST + 1):
            di[i] = c["estops_ok"]
        for i in range(DI_CONNECTED_FIRST, DI_FTA_READY):
            di[i] = c["stations_connected"]
        di[DI_FTA_READY] = c["fta_ready"]
        for a in ALLIANCES:
            for i in range(4):
                di[DI_HUB_SENSOR[a] + i] = self.sensors[a][i]
        return di

    def holding_registers(self):
        hr = [0] * N_HR
        hr[HR_FIELD_IO] = self.cfg["field_io_connection"]
        for a in ALLIANCES:
            hr[HR_TOTAL[a]] = sum(self.counts[a]) & 0xFFFF
            for i in range(4):
                hr[HR_COUNT[a] + i] = self.counts[a][i]
        return hr


def _bits(vals):
    out = bytearray((len(vals) + 7) // 8)
    for i, v in enumerate(vals):
        if v:
            out[i // 8] |= 1 << (i % 8)
    return bytes(out)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        store = self.server.store
        while True:
            hdr = self._recv(7)
            if hdr is None:
                return
            tid, _pid, length, unit = struct.unpack(">HHHB", hdr)
            pdu = self._recv(length - 1)
            if pdu is None:
                return
            body = bytes([unit]) + self._process(store, pdu)
            self.request.sendall(struct.pack(">HHH", tid, 0, len(body)) + body)

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.request.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    @staticmethod
    def _exc(fc, code):
        return bytes([fc | 0x80, code])

    def _process(self, store, pdu):
        fc = pdu[0]
        reset_requested = False
        try:
            with store.lock:
                if fc in (1, 2, 3, 4):
                    addr, qty = struct.unpack(">HH", pdu[1:5])
                    table = {1: store.coils, 2: store.discrete_inputs(),
                             3: store.holding_registers(), 4: store.holding_registers()}[fc]
                    if qty < 1 or addr + qty > len(table):
                        return self._exc(fc, 2)
                    vals = table[addr:addr + qty]
                    data = _bits(vals) if fc in (1, 2) else b"".join(struct.pack(">H", v) for v in vals)
                    return bytes([fc, len(data)]) + data
                if fc in (5, 15):
                    if fc == 5:
                        addr, val = struct.unpack(">HH", pdu[1:5])
                        vals, qty = [val == 0xFF00], 1
                    else:
                        addr, qty, _n = struct.unpack(">HHB", pdu[1:6])
                        vals = [(pdu[6 + i // 8] >> (i % 8)) & 1 for i in range(qty)]
                    if addr + qty > N_COIL:
                        return self._exc(fc, 2)
                    for i, v in enumerate(vals):
                        reset_requested |= store.write_coil(addr + i, v)
                    store.coil_ts = time.monotonic()
                    resp = pdu[:5]
                elif fc in (6, 16):
                    resp = pdu[:5]  # holding registers are read-only here; accept and ignore
                else:
                    return self._exc(fc, 1)
        except (struct.error, IndexError):
            return self._exc(fc, 3)
        if reset_requested:  # outside the lock: reset() locks again
            ep = store.reset()
            if store.on_reset:
                store.on_reset(ep)
        return resp


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


# ---- hub <-> hub link (UDP, JSON) ----
def udp_listener(store, port, stop):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", port))
    s.settimeout(0.5)
    while not stop.is_set():
        try:
            data, _ = s.recvfrom(2048)
            msg = json.loads(data)
        except (socket.timeout, ValueError):
            continue
        if msg.get("type") == "state":
            store.apply_remote(msg)
        elif msg.get("type") == "motor":  # peer side: server relays Cheesy Arena's motor coil
            store.set_motor_cmd(msg.get("on"))
        elif msg.get("type") == "reset":  # peer side: server asks us to zero our counters
            if msg["epoch"] != store.epoch:  # send_reset repeats 3x; reset once per epoch
                store.reset(epoch=msg["epoch"])


def udp_sender(store, peer, port, stop, serving):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while not stop.is_set():
        if not serving:  # peer pushes its counts ~10x/s (also acts as a heartbeat)
            with store.lock:
                msg = {"type": "state", "proto": PROTO, "epoch": store.epoch, "counts": store.counts[store.local],
                       "sensors": store.sensors[store.local]}
        else:  # server relays the peer hub's motor coil ~10x/s (peer fails safe if these stop)
            msg = {"type": "motor", "proto": PROTO, "on": store.coil_motor(store.remote)}
        s.sendto(json.dumps(msg).encode(), (peer, port))
        time.sleep(0.1)


def send_reset(peer, port, epoch):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for _ in range(3):  # UDP: repeat; the epoch makes duplicates harmless
        s.sendto(json.dumps({"type": "reset", "epoch": epoch}).encode(), (peer, port))
        time.sleep(0.02)


# ---- status file (read by OTA updater / selfcheck) ----
def status_writer(store, path, role, stop):
    warned = False
    while not stop.is_set():
        try:
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(store.status(role), f)
            os.replace(tmp, path)
        except OSError as e:
            if not warned:
                log.warning("cannot write status file %s: %s", path, e)
                warned = True
        time.sleep(1)


def selfcheck(path, serve, port):
    """Exit code 0 if the running service looks healthy. Used by fuelhub-apply after an update."""
    try:
        with open(path) as f:
            st = json.load(f)
    except (OSError, ValueError) as e:
        print("FAIL status file: %s" % e)
        return 1
    age = time.time() - st.get("ts", 0)
    if age > 3:
        print("FAIL status file is %.0f s old (service not running?)" % age)
        return 1
    if serve:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
                s.sendall(struct.pack(">HHHBBHH", 1, 0, 6, 1, 3, 0, N_HR))
                hdr = s.recv(7)
                _t, _p, length, _u = struct.unpack(">HHHB", hdr)
                body = b""
                while len(body) < length - 1:
                    body += s.recv(length - 1 - len(body))
            regs = struct.unpack(">%dH" % N_HR, body[2:])
        except (OSError, struct.error) as e:
            print("FAIL modbus: %s" % e)
            return 1
        if regs[HR_FIELD_IO] & 0x0F != 0x0F:
            print("FAIL fieldIoConnection=0x%04x" % regs[HR_FIELD_IO])
            return 1
    print("OK version=%s role=%s last_activity_age_s=%s" % (st["version"], st["role"], st["last_activity_age_s"]))
    return 0


# ---- GPIO / simulation ----
def start_gpio(store, cfg):
    from gpiozero import DigitalInputDevice  # lazy: --simulate runs anywhere
    devs = []
    if cfg.get("pull_up") is not None:
        # gpiozero ties polarity to the pull: pull-up => active low, pull-down => active high
        if cfg["pull_up"] == cfg["active_high"]:
            raise ValueError("pull_up=%s needs active_high=%s" % (cfg["pull_up"], not cfg["pull_up"]))
        kw = {"pull_up": cfg["pull_up"]}
    else:
        kw = {"pull_up": None, "active_state": cfg["active_high"]}
    for ch, pin in enumerate(cfg["pins_bcm"]):
        d = DigitalInputDevice(pin, bounce_time=cfg["debounce_s"], **kw)
        d.when_activated = lambda ch=ch: (store.set_sensor(ch, 1), store.pulse(ch))
        d.when_deactivated = lambda ch=ch: store.set_sensor(ch, 0)
        devs.append(d)
    return devs


def motor_loop(store, cfg, serving, simulate_only, stop):
    """Drive the local hub motor from Cheesy Arena coils (server) or the server's relay (peer)."""
    dev = None
    if not simulate_only:
        from gpiozero import DigitalOutputDevice
        dev = DigitalOutputDevice(cfg["motor_pin_bcm"], active_high=cfg["motor_active_high"], initial_value=False)
    on = 0
    try:
        while not stop.is_set():
            want = store.coil_motor(store.local) if serving else store.peer_motor()
            if want != on:
                on = want
                log.info("hub motor %s", "ON" if on else "OFF")
                if dev:
                    dev.value = on
            time.sleep(0.05)
    finally:
        if dev:
            dev.off()


def simulate(store, stop):
    while not stop.is_set():
        store.pulse(random.randrange(4))
        time.sleep(random.uniform(0.02, 0.2))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--alliance", choices=ALLIANCES, help="which hub this Pi reads")
    ap.add_argument("--serve", action="store_true", help="act as the PLC Cheesy Arena talks to (10.0.100.40)")
    ap.add_argument("--peer", help="IP of the other Pi")
    ap.add_argument("--simulate", action="store_true")
    ap.add_argument("--port", type=int, default=CFG["modbus_port"])
    ap.add_argument("--status-file", default=STATUS_PATH)
    ap.add_argument("--selfcheck", action="store_true", help="check the running service, exit 0 if healthy")
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args()
    if args.version:
        print(VERSION)
        return
    if args.selfcheck:
        sys.exit(selfcheck(args.status_file, args.serve, args.port))
    if not args.alliance:
        ap.error("--alliance is required")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    store, stop = Store(CFG, args.alliance), threading.Event()
    log.info("fuelhub %s starting (alliance=%s serve=%s)", VERSION, args.alliance, args.serve)
    threading.Thread(target=status_writer, args=(store, args.status_file, "server" if args.serve else "peer", stop),
                     daemon=True).start()
    keep = start_gpio(store, CFG) if not args.simulate else None  # noqa: F841
    threading.Thread(target=motor_loop, args=(store, CFG, args.serve, args.simulate, stop), daemon=True).start()
    if args.simulate:
        threading.Thread(target=simulate, args=(store, stop), daemon=True).start()
    threading.Thread(target=udp_listener, args=(store, CFG["udp_port"], stop), daemon=True).start()
    if args.peer:
        threading.Thread(target=udp_sender, args=(store, args.peer, CFG["udp_port"], stop, args.serve),
                         daemon=True).start()
    if args.serve:
        if args.peer:
            store.on_reset = lambda ep: send_reset(args.peer, CFG["udp_port"], ep)
        srv = Server(("0.0.0.0", args.port), Handler)
        srv.store = store
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log.info("PLC emulation on Modbus TCP :%d, local hub=%s", args.port, args.alliance)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        stop.set()


if __name__ == "__main__":
    main()
