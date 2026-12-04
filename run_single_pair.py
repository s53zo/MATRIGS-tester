#!/usr/bin/env python3
import os, sys, csv, argparse, tempfile, subprocess
from pathlib import Path
import pandas as pd

def parse_path_tokens(path_str: str):
    """Extract source and destination device UIDs from a 'Path' string.
    Assumes tokens like 'DEVICE:PORT -> DEVICE:PORT -> ...'.
    Returns (source_uid, dest_uid)."""
    parts = [p.strip() for p in str(path_str).split("->") if p.strip()]
    if not parts:
        return ("", "")
    def dev_from(token: str) -> str:
        # token example: 'RTX-A1:TX' or 'A123:RFIN' or 'AB-AMP-3:1-A'
        return token.split(":")[0].strip()
    src = dev_from(parts[0])
    dst = dev_from(parts[-1])
    return (src, dst)

def load_paths(csv_path: Path):
    df = pd.read_csv(csv_path)
    if "Path" not in df.columns:
        # try to stitch columns if header drift present (Unnamed: ... columns)
        path_cols = [c for c in df.columns if c.startswith("Unnamed:") or c.lower()=="path"]
        if path_cols:
            df["Path"] = df[path_cols].astype(str).agg("".join, axis=1)
        else:
            raise SystemExit(f"CSV '{csv_path}' does not have a 'Path' column.")
    # derive source/destination
    src_list, dst_list = [], []
    for s in df["Path"].astype(str).tolist():
        src, dst = parse_path_tokens(s)
        src_list.append(src); dst_list.append(dst)
    df["__SRC__"] = src_list
    df["__DST__"] = dst_list
    return df

def list_pairs(df):
    sources = sorted(df["__SRC__"].unique().tolist())
    dests   = sorted(df["__DST__"].unique().tolist())
    pairs   = sorted(set(zip(df["__SRC__"], df["__DST__"])))
    return sources, dests, pairs

def pick_interactive(options, label):
    print(f"\nSelect {label}:")
    for i, val in enumerate(options, 1):
        print(f"  {i:2d}) {val}")
    while True:
        raw = input(f"{label} #> ").strip()
        if not raw.isdigit(): 
            print("Enter a number."); continue
        i = int(raw)
        if 1 <= i <= len(options):
            return options[i-1]
        print("Out of range.")

def main():
    ap = argparse.ArgumentParser(description="Run a single source→destination path via measure_v11.py")
    ap.add_argument("--paths-file", type=Path, required=True)
    ap.add_argument("--broker", default="localhost")
    ap.add_argument("--port", type=int, default=4883)
    ap.add_argument("--output-dir", type=Path, default=Path("data/measurements"))
    ap.add_argument("--source", help="Source UID to filter (e.g., VNA-RE)")
    ap.add_argument("--destination", help="Destination UID to filter (e.g., A1 or AB-AMP-3)")
    ap.add_argument("--list", action="store_true", help="Only list available sources/destinations/pairs and exit")
    ap.add_argument("--dry-run", action="store_true", help="Don't execute measure_v11.py, just show what would run")
    ap.add_argument("--python", default=sys.executable, help="Python interpreter to use for measure_v11.py")
    args = ap.parse_args()

    df = load_paths(args.paths_file)
    sources, dests, pairs = list_pairs(df)

    if args.list:
        print("\nSources:")
        for s in sources: print(" ", s)
        print("\nDestinations:")
        for d in dests: print(" ", d)
        print("\nPairs (src → dst):")
        for s,d in pairs: print(f"  {s} -> {d}")
        return

    src = args.source
    dst = args.destination

    if not src:
        src = pick_interactive(sources, "source")
    if not dst:
        # filter destination choices to those reachable from selected source
        dests_for_src = sorted(set(df.loc[df["__SRC__"]==src, "__DST__"].tolist()))
        dst = pick_interactive(dests_for_src, "destination")

    # filter rows
    sub = df[(df["__SRC__"]==src) & (df["__DST__"]==dst)].copy()
    if sub.empty:
        print(f"No rows match source '{src}' and destination '{dst}'.", file=sys.stderr)
        sys.exit(2)

    # write a temp CSV preserving original columns (drop helper cols)
    helper_cols = ["__SRC__", "__DST__"]
    out_df = sub[[c for c in sub.columns if c not in helper_cols]]
    tmp_dir = tempfile.mkdtemp(prefix="matrigs_onepath_")
    out_csv = Path(tmp_dir) / "paths_single.csv"
    out_df.to_csv(out_csv, index=False)
    print(f"\nFiltered to {len(out_df)} row(s) for {src} → {dst}")
    print("Temp CSV:", out_csv)

    cmd = [args.python, str(Path(__file__).resolve().parent / "measure_v11.py"),
           "--paths-file", str(out_csv),
           "--broker", args.broker,
           "--port", str(args.port),
           "--output-dir", str(args.output_dir)]
    print("\nCommand:", " ".join(cmd))

    if args.dry_run:
        return

    # Run the measurement script
    try:
        subprocess.check_call(cmd)
    except subprocess.CalledProcessError as e:
        print(f"measure_v11.py exited with code {e.returncode}", file=sys.stderr)
        sys.exit(e.returncode)

if __name__ == "__main__":
    main()
