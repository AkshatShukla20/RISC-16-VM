"""risc16-vm bridge: mock VM + serial hardware -> WebSocket."""
import asyncio, binascii, struct, time
from contextlib import asynccontextmanager
from pathlib import Path

import serial
from serial.tools import list_ports
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

FRAME = struct.Struct("<HIHHHBB8HHHHHH")
assert FRAME.size == 40

def R(op, rd, rs1, rs2=0): return op << 12 | rd << 9 | rs1 << 6 | rs2 << 3
def I(op, rd, rs1=0, imm=0): return op << 12 | rd << 9 | rs1 << 6 | (imm & 63)
def J(op, off=0): return op << 12 | (off & 0xFFF)

# Fibonacci into DMEM, toggling the LED from a subroutine
DEMO = [I(7,1,0,-1), I(5,1,1,8), I(7,2), I(7,3,0,1), I(7,4,0,10), I(7,5,0,1), I(7,6), I(7,7),
        I(9,2,7), R(0,2,2,3), R(1,3,2,3), R(0,7,7,5), J(13,16), R(1,4,4,5), J(11,-7), J(15),
        R(4,6,6,5), I(9,6,1), J(14)]

class VM:
    def __init__(self):
        self.imem = list(DEMO)
        self.reset()

    def reset(self):
        self.regs, self.dmem = [0] * 8, [0] * 1024
        self.pc = self.ir = self.cycle = self.flags = self.led = 0
        self.sp, self.halted, self.t0 = 0x400, False, time.monotonic()
        self.mem_addr, self.mem_val = 0xFFFF, 0

    def load(self, addr):
        if addr == 0xFF00: return self.led
        if addr == 0xFF02: return int((time.monotonic() - self.t0) * 1000) & 0xFFFF
        return self.dmem[addr & 0x3FF]

    def store(self, addr, val):
        if addr == 0xFF00: self.led = val & 1
        elif addr != 0xFF02: self.dmem[addr & 0x3FF] = val

    def step(self):
        if self.halted: return
        ir = self.ir = self.imem[self.pc] if self.pc < len(self.imem) else 0xF000
        op, rd, rs1, rs2 = ir >> 12, ir >> 9 & 7, ir >> 6 & 7, ir >> 3 & 7
        a, b = self.regs[rs1], self.regs[rs2]
        imm = (ir & 63) - 64 if ir & 32 else ir & 63
        off = ir & 0xFFF
        nxt, out = (self.pc + 1) & 0xFFFF, None
        self.mem_addr, self.mem_val = 0xFFFF, 0
        if op <= 4:
            raw = (a + b, a - b, a & b, a | b, a ^ b)[op]
            out = raw & 0xFFFF
            f = (out == 0) | (out >> 15) << 1
            if op <= 1:  # C = carry (ADD) or borrow (SUB)
                v = (~(a ^ b) if op == 0 else a ^ b) & (a ^ out) & 0x8000
                f |= (raw < 0 or raw > 0xFFFF) << 2 | bool(v) << 3
            else:
                f |= self.flags & 0b1100
            self.flags = f
        elif op == 5: out = (a << (ir & 15)) & 0xFFFF
        elif op == 6: out = a >> (ir & 15)
        elif op == 7: out = imm & 0xFFFF
        elif op in (8, 9):
            self.mem_addr = (a + imm) & 0xFFFF
            if op == 8: out = self.mem_val = self.load(self.mem_addr)
            else:
                self.mem_val = self.regs[rd]
                self.store(self.mem_addr, self.mem_val)
        elif op in (10, 11):
            if (self.flags & 1) == (op == 10):
                nxt = (nxt + (off - 0x1000 if off & 0x800 else off)) & 0xFFFF
        elif op == 12: nxt = off
        elif op == 13:
            self.sp = (self.sp - 1) & 0xFFFF
            self.mem_addr, self.mem_val = self.sp, nxt
            self.store(self.sp, nxt)
            nxt = off
        elif op == 14:
            self.mem_addr = self.sp
            nxt = self.mem_val = self.load(self.sp)
            self.sp = (self.sp + 1) & 0xFFFF
        else:
            self.halted, nxt = True, self.pc
        if out is not None and rd: self.regs[rd] = out
        self.pc = nxt
        self.cycle += 1

vm = VM()
clients = set()
S = dict(mode="mock", running=False, hz=4, dirty=True, port=None, error="")
ser, buf, hw = None, bytearray(), {}

def blank():
    return dict(cycle=0, pc=0, ir=0, sp=0x400, flags=0, regs=[0]*8, mem_addr=0xFFFF,
                mem_val=0, hits=0, misses=0, led=0, halted=False)

def snapshot():
    if S["mode"] == "mock":
        d = {k: getattr(vm, k) for k in ("cycle","pc","ir","sp","flags","regs","mem_addr","mem_val","led","halted")}
        d.update(hits=0, misses=0)
    else:
        d = dict(hw)
    return d | dict(mode=S["mode"], running=S["running"], port=S["port"], error=S["error"], program=vm.imem)

def disconnect():
    global ser
    if ser: ser.close()
    ser, S["port"], S["running"] = None, None, False
    buf.clear()

def send(data):
    if not ser:
        S["error"] = "No board connected. Pick a port and press Connect."
        return False
    try:
        ser.write(data)
        return True
    except serial.SerialException as e:
        disconnect()
        S["error"] = f"Serial link lost: {e}"
        return False

def read_frames():
    if not ser: return
    try:
        buf.extend(ser.read(ser.in_waiting))
    except (serial.SerialException, OSError) as e:
        disconnect()
        S.update(error=f"Serial link lost: {e}", dirty=True)
        return
    while len(buf) >= 40:
        if buf[:2] != b"MV":  # 0x564D little-endian
            del buf[0]
            continue
        f = FRAME.unpack(bytes(buf[:40]))
        if binascii.crc_hqx(bytes(buf[:38]), 0xFFFF) != f[-1]:
            del buf[0]
            S.update(error="Bad CRC: frame dropped.", dirty=True)
            continue
        del buf[:40]
        _, cycle, pc, ir, sp, flags, _op, *rest = f
        regs, (addr, val, hits, misses, _) = rest[:8], rest[8:]
        if cycle < hw["cycle"] or cycle == 0: hw["led"] = 0
        if addr == 0xFF00: hw["led"] = val & 1
        hw.update(cycle=cycle, pc=pc, ir=ir, sp=sp, flags=flags, regs=regs, mem_addr=addr,
                  mem_val=val, hits=hits, misses=misses, halted=ir >> 12 == 15 and cycle > 0)
        if hw["halted"]: S["running"] = False
        S.update(dirty=True, error="")

def handle(m):
    global ser
    c = m.get("cmd")
    S["error"] = ""
    live = S["mode"] == "live"
    if c == "mode":
        disconnect()
        S.update(mode="live" if m.get("value") == "live" else "mock")
        hw.clear(); hw.update(blank())
    elif c == "connect" and live:
        disconnect()
        hw.clear(); hw.update(blank())
        try:
            ser = serial.Serial(m.get("port"), 115200, timeout=0, write_timeout=1)
            S["port"] = m.get("port")
            send(b"P")
        except (serial.SerialException, ValueError) as e:
            S["error"] = f"Could not open port: {e}"
    elif c == "speed":
        S["hz"] = max(1, min(30, int(m.get("value", 4))))
    elif c in ("step", "run", "pause", "reset"):
        sent = send({"step": b"S", "run": b"R", "pause": b"P", "reset": b"T"}[c]) if live else True
        S["running"] = c == "run" and sent
        if not live and c == "step": vm.step()
        if not live and c == "reset": vm.reset()
    S["dirty"] = True

async def pump():
    due = 0
    while True:
        read_frames()
        now = time.monotonic()
        if S["mode"] == "mock" and S["running"] and now >= due:
            vm.step()
            due = now + 1 / S["hz"]
            S.update(dirty=True, running=not vm.halted)
        if S["dirty"]:
            S["dirty"] = False
            data = snapshot()
            for ws in list(clients):
                try: await ws.send_json(data)
                except Exception: clients.discard(ws)
        await asyncio.sleep(1 / 60)

@asynccontextmanager
async def lifespan(_):
    hw.update(blank())
    task = asyncio.create_task(pump())
    yield
    task.cancel()
    disconnect()

app = FastAPI(lifespan=lifespan)

@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")

@app.get("/api/ports")
def ports():
    return [{"device": p.device, "name": p.description} for p in list_ports.comports()]

@app.post("/api/upload")
async def upload(req: Request):
    raw = await req.body()
    if not raw or len(raw) % 2 or len(raw) > 2048:
        raise HTTPException(400, "Program must be 2-2048 bytes, even length.")
    if S["mode"] == "live" and not send(b"L" + struct.pack("<H", len(raw)) + raw):
        raise HTTPException(409, S["error"])
    vm.imem = list(struct.unpack(f"<{len(raw)//2}H", raw))
    handle({"cmd": "reset"})
    return {"words": len(vm.imem)}

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    clients.add(ws)
    S["dirty"] = True
    try:
        while True:
            handle(await ws.receive_json())
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(ws)
