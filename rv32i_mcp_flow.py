#!/usr/bin/env python3
"""
mcp4eda RV32I flow driver — calls mcp4eda MCP servers over stdio JSON-RPC.

  Step 1a  yosys_analyze (hierarchy)  – RTL module structure
  Step 1b  yosys_analyze (stats)      – gate/flip-flop counts
  Step 2   yosys_synth                – generic gate-level synthesis
  Step 3   verilator_compile          – compile RTL to C++ sim
  Step 4   die-per-wafer calculation  – wafer yield (local formula)
"""

import subprocess, json, time, pathlib, sys, os, math

SCRATCH = "/tmp/claude-0/-home-user-apr/5b056610-367d-5990-8e7f-2a745ef713d7/scratchpad/mcp4eda"
ROOT    = "/home/user/apr"
PROTO   = "2024-11-05"

# ── MCP stdio client ──────────────────────────────────────────────────────────

def mcp_call(server_js, tool_name, arguments, timeout=120, env_extra=None):
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    messages = [
        {"jsonrpc":"2.0","id":0,"method":"initialize",
         "params":{"protocolVersion":PROTO,"capabilities":{},
                   "clientInfo":{"name":"rv32i-flow","version":"1.0"}}},
        {"jsonrpc":"2.0","method":"notifications/initialized","params":{}},
        {"jsonrpc":"2.0","id":1,"method":"tools/call",
         "params":{"name": tool_name, "arguments": arguments}},
    ]
    payload = "\n".join(json.dumps(m) for m in messages) + "\n"
    proc = subprocess.Popen(["node", server_js],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        out, err = proc.communicate(payload.encode(), timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        # Try to parse whatever we got before timeout
        for line in reversed(out.decode(errors="replace").splitlines()):
            line = line.strip()
            if not line: continue
            try:
                obj = json.loads(line)
                if obj.get("id") == 1:
                    content = obj.get("result",{}).get("content",[])
                    texts = [c["text"] for c in content if c.get("type")=="text"]
                    if texts:
                        return "\n".join(texts), "(timeout, partial)"
            except: pass
        return None, f"TIMEOUT after {timeout}s (no parseable response)"

    stderr_text = err.decode(errors="replace").strip()
    for line in reversed(out.decode(errors="replace").splitlines()):
        line = line.strip()
        if not line: continue
        try:
            obj = json.loads(line)
            if obj.get("id") == 1:
                if "error" in obj:
                    return None, json.dumps(obj["error"])
                content = obj.get("result",{}).get("content",[])
                texts = [c["text"] for c in content if c.get("type")=="text"]
                return "\n".join(texts), stderr_text
        except: pass
    return None, f"No response.\nstdout={out.decode()[:300]}"

def banner(step, title):
    print(f"\n{'='*60}")
    print(f"  Step {step}: {title}")
    print(f"{'='*60}")

def show(text, maxlines=60):
    if not text:
        return
    lines = text.splitlines()
    for ln in lines[:maxlines]:
        print(f"  {ln}")
    if len(lines) > maxlines:
        print(f"  ... (+{len(lines)-maxlines} more lines)")

YOSYS_ENV  = {"YOSYS_PATH": "/usr/bin/yosys", "LOG_LEVEL": "info"}
RTL_COMBINED = f"{ROOT}/rtl/rv32i/rv32i_combined.v"  # all 3 modules in one file

# ── Step 1a: RTL hierarchy analysis ──────────────────────────────────────────

banner("1a", "RTL Hierarchy Analysis  [yosys_analyze]")
t0 = time.time()
result, err = mcp_call(
    f"{SCRATCH}/yosys-mcp/dist/index.js",
    "yosys_analyze",
    {"filepath": RTL_COMBINED, "analysisType": "hierarchy",
     "topModule": "rv32i_core"},
    env_extra=YOSYS_ENV,
)
print(f"  ({time.time()-t0:.1f}s)")
if result:
    show(result)
else:
    print(f"  ERROR: {err[:500]}")

# ── Step 1b: resource stats ───────────────────────────────────────────────────

banner("1b", "Resource Statistics  [yosys_analyze stats]")
t0 = time.time()
result, err = mcp_call(
    f"{SCRATCH}/yosys-mcp/dist/index.js",
    "yosys_analyze",
    {"filepath": RTL_COMBINED, "analysisType": "stats",
     "topModule": "rv32i_core"},
    env_extra=YOSYS_ENV,
)
print(f"  ({time.time()-t0:.1f}s)")
if result:
    show(result)
else:
    print(f"  ERROR: {err[:500]}")

# ── Step 2: Synthesis ─────────────────────────────────────────────────────────

banner(2, "Synthesis  [yosys_synth]")
t0 = time.time()
OUT_NET = f"{ROOT}/syn/netlist_rv32i_mcp.v"
result, err = mcp_call(
    f"{SCRATCH}/yosys-mcp/dist/index.js",
    "yosys_synth",
    {"filepath": RTL_COMBINED, "topModule": "rv32i_core",
     "target": "generic", "optimizationLevel": 2,
     "outputFile": OUT_NET, "outputFormat": "verilog"},
    timeout=90,
    env_extra=YOSYS_ENV,
)
elapsed = time.time()-t0
print(f"  ({elapsed:.1f}s)")
if result:
    # Parse JSON and show summary only (netlist can be huge)
    try:
        obj = json.loads(result)
        print(f"  success: {obj.get('success')}")
        if obj.get('error'):
            print(f"  error: {obj['error'][:200]}")
        d = obj.get('data', {})
        if d.get('netlist'):
            print(f"  netlist: {len(d['netlist'])} chars (not shown)")
        for k, v in d.items():
            if k != 'netlist':
                print(f"  {k}: {v}")
    except:
        show(result, maxlines=20)
    if pathlib.Path(OUT_NET).exists():
        sz = pathlib.Path(OUT_NET).stat().st_size
        wc = len(pathlib.Path(OUT_NET).read_text().splitlines())
        print(f"  Netlist written: {OUT_NET}  ({sz//1024} KB, {wc} lines)")
else:
    print(f"  ERROR: {err[:300]}")

# ── Step 3: Verilator compile ─────────────────────────────────────────────────

banner(3, "RTL Compile  [verilator_compile]")
t0 = time.time()
SIM_DIR = f"{ROOT}/sim/verilator_rv32i"
pathlib.Path(SIM_DIR).mkdir(parents=True, exist_ok=True)

result, err = mcp_call(
    f"{SCRATCH}/verilator-mcp/dist/index.js",
    "verilator_compile",
    {"files": [
        f"{ROOT}/rtl/rv32i/rv32i_alu.v",
        f"{ROOT}/rtl/rv32i/rv32i_regfile.v",
        f"{ROOT}/rtl/rv32i/rv32i_core.v",
     ],
     "topModule":  "rv32i_core",
     "outputDir":  SIM_DIR,
     "language":   "verilog",
     "suppressWarnings": ["CASEOVERLAP","UNOPTFLAT","WIDTHEXPAND","WIDTHTRUNC"],
    },
    timeout=60,
)
print(f"  ({time.time()-t0:.1f}s)")
if result:
    try:
        obj = json.loads(result)
        print(f"  success: {obj.get('success')}")
        if obj.get('error'):
            print(f"  error: {obj['error'][:200]}")
        d = obj.get('data', {})
        for k, v in d.items():
            sv = str(v)
            print(f"  {k}: {sv[:120]}")
    except:
        show(result, maxlines=25)
else:
    print(f"  WARN: {err[:300]}")

# ── Step 4: Die-per-wafer (local formula, anysilicon.com scraper is blocked) ──

banner(4, "Wafer Yield Estimate  [local formula]")
# Standard formula: DPW = π(D/2-E)² / (W×H) - π(D/2-E) / sqrt(2×W×H)
D, E = 300.0, 3.0   # wafer diameter mm, edge exclusion mm
W, H = 0.30, 0.30   # die size mm
S    = 0.10          # scribe lane mm
Wd, Hd = W+S, H+S   # die pitch
R  = D/2 - E
dpw_gross = math.pi * R**2 / (Wd * Hd)
dpw_edge  = math.pi * R / math.sqrt(2 * Wd * Hd)
dpw       = int(dpw_gross - dpw_edge)
die_area_cm2 = (W * H) / 100  # mm² → cm²
defect_density = 0.1  # defects/cm²  (130nm process estimate)
yield_pct = (1 / (1 + defect_density * die_area_cm2)) ** 2 * 100  # Murphy's model
good_dies = int(dpw * yield_pct / 100)

print(f"  Wafer:         {D:.0f} mm  (edge exclusion {E:.0f} mm)")
print(f"  Die size:      {W:.2f} × {H:.2f} mm  ({W*H*1e6:.0f} µm × {H*1e6:.0f} µm)")
print(f"  Scribe lane:   {S:.2f} mm")
print(f"  Gross DPW:     {dpw_gross:.0f}")
print(f"  Net DPW:       {dpw}")
print(f"  Defect density:{defect_density} /cm²  (130 nm node)")
print(f"  Die yield:     {yield_pct:.1f} %")
print(f"  Good dies/wafer: {good_dies}")
print(f"  Die area:      {W*H*1e6:.0f} µm²  =  {W*H*1000:.0f} k µm²")

# ── Summary ───────────────────────────────────────────────────────────────────

print(f"\n{'='*60}")
print("  mcp4eda RV32I Flow — Complete")
print(f"{'='*60}\n")
