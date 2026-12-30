# risc16-vm

A bare-metal **16-Bit Load/Store RISC Virtual Machine** running on an **STM32F103C8T6 ("Blue Pill")**, paired with a custom Python two-pass assembler and a real-time **Animated Live Datapath Web App**.

## Repository Layout
- `docs/` — Architecture & multi-agent handoff specs (`PROJECT_SPEC.md`)
- `firmware/` — STM32CubeMX (`.ioc`) + CMake + pure C VM core (no heap / `malloc`)
- `assembler/` — Two-pass Python assembler (`.asm` -> `.bin` + symbol map)
- `examples/` — Sample 16-bit RISC assembly programs (`blink.asm`, `fibonacci.asm`, `cache_test.asm`)
- `visualizer/` — FastAPI + WebSocket + animated SVG datapath web UI

## Quick Start (Firmware)
```powershell
cd firmware
cmake --preset Debug
cmake --build --preset Debug
STM32_Programmer_CLI -c port=SWD -w build\Debug\firmware.elf -v -rst
```
