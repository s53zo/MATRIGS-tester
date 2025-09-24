#!/usr/bin/env python3
"""
matrigs_routes.py – Derive all RTX→antenna/AB paths and coverage set
"""

import argparse, subprocess, re, html, json, xml.etree.ElementTree as ET
import networkx as nx, pandas as pd, sys, pathlib, shlex
import urllib.request


# ── CONFIG ──────────────────────────────────────────────────────────────────
BROKER_HOST = "10.0.10.9"
BROKER_PORT = 4883
# XML_PATH    = pathlib.Path("diagram.xml")
XML_URL = "http://10.0.10.9/diagram.xml"

OUT = {
    "one"      : "paths_shortest.csv",
    "all_min"  : "paths_all_shortest.csv",
    "plus3"    : "paths_shortest_plus3hops.csv",
    "all"      : "paths_all.csv",
    "cover"    : "paths_coverage.csv",
}

# ── CLI ─────────────────────────────────────────────────────────────────────
cli = argparse.ArgumentParser(description="Build RTX→antenna routing tables")
cli.add_argument("-d","--debug-node", help="UID to debug (e.g. A1-10-1)")
args = cli.parse_args()

# ── 1. SCRAPE DEVICE LIST (dt/+/d/+) ───────────────────────────────────────
print("Collecting device names …", end=" ", flush=True)
cmd_dev = [
    "mosquitto_sub","-h",BROKER_HOST,"-p",str(BROKER_PORT),
    "-t","matrigs/0/dt/+/d/+","-F","%t\n","-W","2"
]
dev_proc = subprocess.run(cmd_dev, capture_output=True, text=True)
rx = re.compile(r"/d/([^/]+)$")
MQTT_DEV = {rx.search(t).group(1) for t in dev_proc.stdout.splitlines()
            if rx.search(t)}
print(f"{len(MQTT_DEV)} devices")

# ── 2. SCRAPE ANTENNA LIST (sta/*/available) ───────────────────────────────
print("Collecting antenna names …", end=" ", flush=True)
cmd_ant = [
    "mosquitto_sub",
    "-h", BROKER_HOST, "-p", str(BROKER_PORT),
    "-t", "matrigs/0/sta/+/available",
    "-W", "2"                 # wait up to 2 s for retained msgs then exit
]
ant_proc = subprocess.run(cmd_ant, capture_output=True, text=True)
antenna_names = set()
for line in ant_proc.stdout.splitlines():
    line = line.strip()
    if not line:
        continue
    try:
        payload = json.loads(line)
        antenna_names.update(payload.keys())
    except json.JSONDecodeError:
        # If the broker prepends the topic (rare when no -F given), strip it:
        if "{" in line:
            try:
                _, json_part = line.split(" ", 1)
                antenna_names.update(json.loads(json_part).keys())
            except Exception:
                pass

antenna_names = sorted(antenna_names)
print(f"{len(antenna_names)} antennas")

# ── 3. PARSE DRAW.IO – BUILD DIRECTED GRAPH ────────────────────────────────
print("Parsing Matrigs XML …", end=" ", flush=True)
#tree = ET.parse(XML_PATH)

with urllib.request.urlopen(XML_URL) as resp:
    tree = ET.parse(resp)

root = tree.getroot()
    
port_info = {}
for obj in root.iter("object"):
    uid  = obj.get("PORTOFUID") or obj.get("UID")
    port = obj.get("PORT")
    ptyp = obj.get("PORTTYPE")
    if uid and port and ptyp and uid in MQTT_DEV:
        port_info.setdefault(uid, {})[port] = ptyp

def node(uid_port):
    uid, port = uid_port.split(":",1)
    ptyp = port_info.get(uid,{}).get(port)
    return (f"{uid}:{port}", ptyp) if ptyp else (None,None)

DG = nx.DiGraph()

for cell in root.findall('.//mxCell[@edge="1"]'):
    eid = cell.get("EID")
    if not eid: continue
    left,right = eid.split("^")
    nL,tL = node(left)
    nR,tR = node(right)
    if None in (nL,nR): continue
    if tL=="RFOUT" and tR=="RFIN": DG.add_edge(nL,nR)
    if tR=="RFOUT" and tL=="RFIN": DG.add_edge(nR,nL)

for uid,ps in port_info.items():        # internal edges
    ins  = [p for p,t in ps.items() if t=="RFIN"]
    outs = [p for p,t in ps.items() if t=="RFOUT"]
    for i in ins:
        for o in outs:
            DG.add_edge(f"{uid}:{i}", f"{uid}:{o}")
    for p in ps:                        # ensure isolated nodes
        DG.add_node(f"{uid}:{p}")

print(f"{len(DG)} port-nodes, {DG.size()} directed edges")

# ── 4. SOURCE & GOAL PORT LISTS ─────────────────────────────────────────────
src_nodes  = [f"{u}:{p}" for u,ps in port_info.items()
              if u.startswith(("RTX-","VNA-")) for p,t in ps.items() if t=="RFOUT"]

goal_nodes = [f"{u}:{p}" for u,ps in port_info.items()
              if u in antenna_names   for p,t in ps.items() if t=="RFIN"]

print(f"Sources: {len(src_nodes)}   Goals: {len(goal_nodes)}")

def add_row(lst, src, tgt, path):
    lst.append({"RTX":src.split(':')[0],"Antenna":tgt.split(':')[0],
                "Hops":len(path)-1,"Path":" -> ".join(path)})

# 4-A one shortest
rows = []
for s in src_nodes:
    for g in goal_nodes:
        if nx.has_path(DG,s,g):
            add_row(rows,s,g,nx.shortest_path(DG,s,g))
pd.DataFrame(rows).to_csv(OUT["one"],index=False)
print(f"  • {OUT['one']}     ({len(rows)})")

# 4-B all shortest ties
rows=[]
for s in src_nodes:
    for g in goal_nodes:
        if nx.has_path(DG,s,g):
            for p in nx.all_shortest_paths(DG,s,g):
                add_row(rows,s,g,p)
pd.DataFrame(rows).to_csv(OUT["all_min"],index=False)
print(f"  • {OUT['all_min']}  ({len(rows)})")

# 4-C ≤ shortest+3
rows=[]
for s in src_nodes:
    for g in goal_nodes:
        if nx.has_path(DG,s,g):
            hmin=len(nx.shortest_path(DG,s,g))-1
            for p in nx.all_simple_paths(DG,s,g,cutoff=hmin+3):
                if len(p)-1<=hmin+3:
                    add_row(rows,s,g,p)
pd.DataFrame(rows).to_csv(OUT["plus3"],index=False)
print(f"  • {OUT['plus3']}   ({len(rows)})")

# 4-D all simple
rows=[]
for s in src_nodes:
    for g in goal_nodes:
        for p in nx.all_simple_paths(DG,s,g):
            add_row(rows,s,g,p)
pd.DataFrame(rows).to_csv(OUT["all"],index=False)
print(f"  • {OUT['all']}      ({len(rows)})")

# ── 5. COVERAGE SET (antennas + AB RX/TX) ──────────────────────────────────
ab_targets={u for u,ps in port_info.items()
            if u.startswith("AB-") and {'RX','TX'}.issubset(ps)}
dest=set()
for u,ps in port_info.items():
    if u in antenna_names:
        dest|={f"{u}:{p}" for p,t in ps.items() if t=="RFIN"}
    elif u in ab_targets:
        dest|={f"{u}:{p}" for p in ('RX','TX') if p in ps}

candidates=pd.read_csv(OUT["all"])
tail=lambda x:x.split(' -> ')[-1]
candidates=candidates[candidates.Path.apply(tail).isin(dest)]

to_cover=set(MQTT_DEV); covered=set(); sel=[]
while to_cover:
    best_gain=0; best_idx=None
    for idx,row in candidates.iterrows():
        devs={n.split(':')[0] for n in row.Path.split(' -> ')}
        gain=len(devs-covered)
        if gain>best_gain:
            best_gain,best_idx=gain,idx
            if gain==len(to_cover):break
    if best_gain==0:break
    row=candidates.loc[best_idx]
    sel.append(row)
    covered|={n.split(':')[0] for n in row.Path.split(' -> ')}
    to_cover=MQTT_DEV-covered
    candidates=candidates.drop(best_idx)

if to_cover:
    miss = ", ".join(sorted(to_cover))
    print(f"WARNING: {len(to_cover)} devices still uncovered:")
    print("  " + miss)
else:
    print("All devices covered")
    
pd.DataFrame(sel).to_csv(OUT["cover"],index=False)
print(f"  • {OUT['cover']}         ({len(sel)})")

# ── 6. DEBUG NODE -----------------------------------------------------------
if args.debug_node:
    uid=args.debug_node.strip()
    print(f"\nDEBUG ROUTES TO {uid}\n"+("-"*60))
    if uid not in port_info:
        print("UID not present in diagram")
    else:
        tgt=[f"{uid}:{p}" for p,t in port_info[uid].items() if t=="RFIN"]
        if not tgt:
            print("No RFIN port; nothing to debug")
        else:
            for s in src_nodes:
                for g in tgt:
                    try:
                        p=nx.shortest_path(DG,s,g)
                        print(f"OK  {s} → {g} ({len(p)-1})")
                    except nx.NetworkXNoPath:
                        print(f"NO PATH  {s} → {g}")
    print("-"*60)

# ── 10 ▸ AB-coverage: shortest path to every AB input (RX,TX,1,2) ──────────────
AB_COVER_FILE = "paths_ABcoverage.csv"

# Helper: accept AB selectors that have RX+TX *or* 1+2 inputs; reject A/B only
def is_valid_ab(uid: str, pmap: dict[str, str]) -> bool:
    if not uid.startswith("AB-"):
        return False
    wanted_pairs = ({"RX", "TX"}, {"1", "2"})
    return any(pair.issubset(pmap.keys()) for pair in wanted_pairs)

# 10-A ▸ collect qualifying AB selectors
ab_uid_set = {uid for uid, pmap in port_info.items() if is_valid_ab(uid, pmap)}

# 10-B ▸ build destination port list (include only present pins)
ab_dest_ports = [
    f"{uid}:{pin}"
    for uid in ab_uid_set
    for pin in ("RX", "TX", "1", "2")
    if pin in port_info[uid]
]

# 10-C ▸ enumerate shortest paths
rows = []
for src in src_nodes:              # each RTX-TX port
    for dst in ab_dest_ports:      # each selected AB input
        try:
            path = nx.shortest_path(DG, src, dst)
        except nx.NetworkXNoPath:
            continue               # unreachable (should be rare)
        rows.append({
            "RTX"    : src.split(":")[0],
            "AB"     : dst.split(":")[0],
            "ABPORT" : dst.split(":")[1],   # RX / TX / 1 / 2
            "Hops"   : len(path) - 1,
            "Path"   : " -> ".join(path),
        })

# 10-D ▸ write CSV
df_ab = pd.DataFrame(rows).sort_values(["RTX", "AB", "ABPORT"])
df_ab.to_csv(AB_COVER_FILE, index=False)
print(f"  • {AB_COVER_FILE} ({len(df_ab)} rows)")

# ?????? 11 ??? VNA-RE-coverage: minimal path set to all antennas & AB selectors ??????????????????
OUT_FILE = "paths_VNA-RE_to_ANTs_and_AB_switches.csv"

# 11-A ??? source ports on VNA-RE  (use only the ones you really want)
SRC_DEVICE  = "VNA-RE"
SRC_PORTS   = [f"{SRC_DEVICE}:{p}" for p in port_info[SRC_DEVICE]]     # e.g. ":A" ???

# 11-B ??? build destination-port list  (antennas + measurement-capable ABs)
dest_ports = []
for uid, pmap in port_info.items():
    if uid in antenna_names:                           # every antenna RFIN pin
        dest_ports += [f"{uid}:{pin}"
                       for pin, t in pmap.items() if t == "RFIN"]

    # keep only AB selectors accepted by is_valid_ab (RX+TX or 1+2)
    elif uid.startswith("AB-") and is_valid_ab(uid, pmap):
        dest_ports += [f"{uid}:{pin}" for pin in pmap]     # every real pin

# 11-C ??? restrict coverage to devices that are *reachable* from VNA-RE
reachable_devs = set()
for d in MQTT_DEV:                                    # any device you care about
    if any(
        nx.has_path(DG, src, f"{d}:{pin}")            # at least one port reachable?
        for src in SRC_PORTS
        for pin in port_info.get(d, {})
    ):
        reachable_devs.add(d)

# 11-D ??? enumerate shortest and near-shortest paths  (??? L + EXTRA_HOPS hops)
EXTRA_HOPS = 4               # tweak if you still miss devices
rows = []

for src in SRC_PORTS:
    for dst in dest_ports:
        try:
            L = nx.shortest_path_length(DG, src, dst)          # true optimum
        except nx.NetworkXNoPath:
            continue                                           # unreachable

        # generator of simple paths, ordered by length
        for path in nx.shortest_simple_paths(DG, src, dst):
            hops = len(path) - 1
            if hops > L + EXTRA_HOPS:                          # too long ??? stop
                break
            rows.append({
                "SRC"      : SRC_DEVICE,
                "DEST"     : dst.split(":")[0],
                "DESTPORT" : dst.split(":")[1],
                "Hops"     : hops,
                "Path"     : " -> ".join(path),
            })

candidates = pd.DataFrame(rows).drop_duplicates("Path")

# 11-E ??? greedy set-cover on reachable devices
to_cover = reachable_devs.copy()
covered  = set()
selected = []
while to_cover:
    best_gain = 0
    best_idx  = None
    for idx, row in candidates.iterrows():
        devs = {n.split(":")[0] for n in row.Path.split(" -> ")}
        gain = len(devs - covered)
        if gain > best_gain:
            best_gain, best_idx = gain, idx
            if gain == len(to_cover):                # perfect ??? can exit early
                break
    if best_gain == 0:
        break                                        # nothing left to improve
    row = candidates.loc[best_idx]
    selected.append(row.to_dict())
    covered |= {n.split(":")[0] for n in row.Path.split(" -> ")}
    to_cover  = to_cover - covered
    candidates = candidates.drop(best_idx)

# 11-G ??? ensure every measurement-capable AB selector is represented
ab_needed = {uid for uid in port_info
             if uid.startswith("AB-") and is_valid_ab(uid, port_info[uid])}
have_ab   = {row["DEST"] for row in selected if row["DEST"] in ab_needed}
missing_ab = ab_needed - have_ab

for ab in sorted(missing_ab):
    # choose the shortest VNA-RE ??? any input of this AB selector
    best_path = None
    best_hops = 1e9
    for pin in port_info[ab]:
        dst = f"{ab}:{pin}"
        try:
            path = nx.shortest_path(DG, SRC_PORTS[0], dst)    # pick first VNA port
        except nx.NetworkXNoPath:
            continue
        hops = len(path) - 1
        if hops < best_hops:
            best_path, best_hops = path, hops
    if best_path is None:
        print(f"  ??? {ab} unreachable ??? skipped")
        continue
    selected.append({
        "SRC"      : SRC_DEVICE,
        "DEST"     : ab,
        "DESTPORT" : best_path[-1].split(":")[1],
        "Hops"     : best_hops,
        "Path"     : " -> ".join(best_path),
    })

print(f"Added {len(missing_ab)} AB-selector paths")

# 11-F ??? summary & write CSV
missed = reachable_devs - covered
if missed:
    print(f"WARNING: {len(missed)} reachable device(s) still uncovered:")
    print("  " + ", ".join(sorted(missed)))
else:
    print("All *reachable* devices covered")

df_sel = pd.DataFrame(selected).sort_values(["DEST", "DESTPORT"])
df_sel.to_csv(OUT_FILE, index=False)
print(f"  ??? {OUT_FILE} ({len(df_sel)})")

print ("")
print("-"*60)

print("Done.")