#!/usr/bin/env python3
"""
diagnose.py - RF Switching Matrix Fault Diagnoser

This script pinpoints faulty devices in an RF matrix by comparing known
bad paths with the results of new, strategically chosen measurements.

It uses a process of elimination and a confidence score to identify the
component most likely responsible for a high SWR reading.
"""
import argparse
import pandas as pd
import json
import subprocess
import tempfile
import pathlib
import sys
import re
from typing import Dict, Set, Optional, Tuple

# --- Constants ---
SWR_THRESHOLD = 3.0
LEARNING_RATE = 0.35
CONCLUSION_THRESHOLD = 0.95
MAX_TEST_RUNS = 50


class MeasurementRunner:
    """
    A wrapper to execute measurements using the existing measure_v11.py script.
    """

    def __init__(self, broker: str, port: int, debug: bool = False):
        self.broker = broker
        self.port = port
        self.debug = debug
        self.script_path = pathlib.Path(__file__).parent / "measure_v11.py"

        if not self.script_path.exists():
            print(f"FATAL: 'measure_v11.py' not found in the same directory.", file=sys.stderr)
            sys.exit(1)

    def measure_path(self, path_info: pd.Series, src_col: str, dest_col: str, freq: int) -> Optional[float]:
        """
        Takes a path, runs a measurement at a *specific frequency*, and returns the avg SWR.
        """
        with tempfile.TemporaryDirectory() as tempdir:
            temp_dir = pathlib.Path(tempdir)
            temp_csv = temp_dir / "diag_path.csv"
            output_dir = temp_dir / "data"
            output_dir.mkdir()

            path_df = pd.DataFrame([path_info])
            
            rename_map = {
                src_col: "RTX",
                dest_col: "AB"
            }
            path_df = path_df.rename(columns=rename_map)

            path_df.to_csv(temp_csv, index=False)

            cmd = [
                sys.executable, str(self.script_path),
                "--paths-file", str(temp_csv),
                "--broker", self.broker,
                "--port", str(self.port),
                "--output-dir", str(output_dir),
                "--freq", str(freq)
            ]
            if self.debug:
                print(f"  [Runner] Executing: {' '.join(cmd)}")
            
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0 and self.debug:
                print(f"  [Runner] Warning: measure_v10.py exited with code {proc.returncode}")
                print(f"  [Runner] STDOUT: {proc.stdout}")
                print(f"  [Runner] STDERR: {proc.stderr}")

            jsonl_path = output_dir / "measure.jsonl"
            if not jsonl_path.exists():
                return None

            swr_values = []
            with open(jsonl_path, "r") as f:
                for line in f:
                    try:
                        data = json.loads(line)
                        if "SWR" in data:
                            swr_values.append(float(data["SWR"]))
                    except (json.JSONDecodeError, KeyError):
                        continue
            
            if not swr_values:
                return None

            return sum(swr_values) / len(swr_values)


class Diagnoser:
    """
    Orchestrates the diagnostic process.
    """

    def __init__(self, args):
        self.all_paths_file = args.all_paths
        self.bad_results_file = args.bad_results
        self.swr_threshold = args.swr_threshold
        self.runner = MeasurementRunner(args.broker, args.port, args.debug)
        
        self.all_paths_df: pd.DataFrame = None
        self.initial_bad_paths: Dict[str, int] = {} # Stores {path_str: frequency}
        self.suspect_scores: Dict[str, float] = {}
        self.tested_paths: Dict[str, str] = {}
        
        self.src_col_name: Optional[str] = None
        self.dest_col_name: Optional[str] = None

    @staticmethod
    def get_devices_from_path(path_str: str) -> Set[str]:
        """Extracts all unique device UIDs from a path string."""
        return set(re.findall(r"([A-Z0-9\-\_]+):", path_str))


    def load_data(self):
        """
        Loads data from a potentially mixed-format CSV and finds source/destination columns.
        This custom loader handles files with both 4 and 5 columns.
        """
        print(f"[*] Loading all possible paths from '{self.all_paths_file}'...")
        import csv
        
        rows = []
        final_columns = ['SRC', 'DEST', 'DESTPORT', 'Hops', 'Path']
        
        try:
            with open(self.all_paths_file, 'r', encoding='utf-8', errors='ignore') as f:
                reader = csv.reader(f)
                next(reader) # Skip the header row.

                for i, row in enumerate(reader, 1):
                    if not row or not row[0]: continue

                    if row[0] == final_columns[0] and row[1] == final_columns[1]: continue
                    
                    if len(row) >= 5:
                        path = ",".join(row[4:])
                        unified_row = row[:4] + [path]
                        rows.append(unified_row)
                    elif len(row) == 4:
                        row.insert(2, None)
                        rows.append(row)

            self.all_paths_df = pd.DataFrame(rows, columns=final_columns)
            self.all_paths_df['Hops'] = pd.to_numeric(self.all_paths_df['Hops'], errors='coerce')
            self.all_paths_df.dropna(subset=['Hops', 'Path'], inplace=True)
            self.all_paths_df['Hops'] = self.all_paths_df['Hops'].astype(int)
            # --- ADD THIS LINE TO PREVENT WHITESPACE ISSUES ---
            self.all_paths_df['Path'] = self.all_paths_df['Path'].str.strip()

        except Exception as e:
            print(f"FATAL: Failed to parse the CSV file '{self.all_paths_file}'. Error: {e}", file=sys.stderr)
            sys.exit(1)
        
        possible_src_cols = ['SRC', 'RTX']
        possible_dest_cols = ['DEST', 'Antenna', 'AB']

        for col in possible_src_cols:
            if col in self.all_paths_df.columns: self.src_col_name = col
        for col in possible_dest_cols:
            if col in self.all_paths_df.columns: self.dest_col_name = col
        
        if not self.src_col_name or not self.dest_col_name:
            print(f"FATAL: Could not find source/destination columns in the parsed data.", file=sys.stderr)
            sys.exit(1)
        
        print(f"[*] Using '{self.src_col_name}' as source and '{self.dest_col_name}' as destination.")

        print(f"[*] Loading initial bad measurements from '{self.bad_results_file}'...")
        with open(self.bad_results_file, "r") as f:
            for line in f:
                try:
                    data = json.loads(line)
                    if "SWR" in data and data["SWR"] > self.swr_threshold:
                        path = data.get("path", "")
                        if path:
                            # --- ADD STRIP() HERE AS WELL ---
                            path = path.strip()
                            frequency = data.get("f")
                            if path and frequency:
                                self.initial_bad_paths[path] = int(frequency)
                                self.tested_paths[path] = "BAD"
                except (json.JSONDecodeError, KeyError):
                    continue
        print(f"[*] Found {len(self.initial_bad_paths)} initial bad path(s).")

    def initialize_scores(self):
        """Identifies all devices in bad paths and sets their initial score."""
        initial_suspects = set()
        for path in self.initial_bad_paths.keys():
            initial_suspects.update(self.get_devices_from_path(path))
        for suspect in initial_suspects:
            self.suspect_scores[suspect] = 0.5
        print(f"[*] Identified {len(self.suspect_scores)} initial suspects.")

    def update_scores(self, path_str: str, result: str):
        """Updates confidence scores based on a new measurement result."""
        devices_in_path = self.get_devices_from_path(path_str)
        print(f"  -> Path is {result}. Updating scores for {len(devices_in_path)} devices...")
        for device in self.suspect_scores.keys():
            if device in devices_in_path:
                p_old = self.suspect_scores[device]
                if result == 'BAD':
                    p_new = p_old + LEARNING_RATE * (1 - p_old)
                else:
                    p_new = p_old - LEARNING_RATE * p_old
                self.suspect_scores[device] = max(0, min(1, p_new))


# In diagnose.py

    def select_next_best_test(self) -> Optional[Tuple[pd.Series, int]]:
        """
        Selects the most informative path to test next. This version prioritizes
        paths where the suspect is the final destination.
        """
        if not self.suspect_scores:
            return None, None

        # --- START CORRECTION ---
        # The faulty check that stopped the planner was removed from here.
        max_score = max(self.suspect_scores.values())
        top_suspects = {device for device, score in self.suspect_scores.items() if score == max_score}
        # --- END CORRECTION ---

        # STRATEGY 1 (ISOLATE): Prioritize directly testing a top suspect.
        possible_iso_tests = []
        for suspect in top_suspects:
            iso_candidates = self.all_paths_df[
                self.all_paths_df['Path'].apply(lambda p: suspect in self.get_devices_from_path(p)) &
                ~self.all_paths_df['Path'].isin(self.tested_paths)
            ].copy()
            
            if not iso_candidates.empty:
                iso_candidates['is_endpoint'] = iso_candidates[self.dest_col_name] == suspect
                best_iso_test = iso_candidates.sort_values(
                    by=['is_endpoint', 'Hops'], ascending=[False, True]
                ).iloc[0]
                possible_iso_tests.append(best_iso_test)

        if possible_iso_tests:
            final_iso_test = sorted(possible_iso_tests, key=lambda x: (not x['is_endpoint'], x['Hops']))[0]
            suspect_to_test = [s for s in top_suspects if s in self.get_devices_from_path(final_iso_test['Path'])][0]
            
            iso_freq = None
            for path, freq in self.initial_bad_paths.items():
                if suspect_to_test in self.get_devices_from_path(path):
                    iso_freq = freq
                    break
            
            if iso_freq:
                if final_iso_test['is_endpoint']:
                     print(f"[*] Best next test (Isolate): Testing suspect '{suspect_to_test}' as the direct destination.")
                else:
                     print(f"[*] Best next test (Isolate): Testing suspect '{suspect_to_test}' on its shortest available path.")
                return final_iso_test, iso_freq

        # STRATEGY 2 (BYPASS): Fallback plan
        for suspect in top_suspects:
             for bad_path_str, bad_freq in self.initial_bad_paths.items():
                if suspect in self.get_devices_from_path(bad_path_str):
                    path_lookup = self.all_paths_df[self.all_paths_df['Path'] == bad_path_str]
                    if path_lookup.empty: continue
                    original_bad_path = path_lookup.iloc[0]
                    original_devices = self.get_devices_from_path(bad_path_str)
                    
                    candidates = self.all_paths_df[self.all_paths_df[self.dest_col_name] == original_bad_path[self.dest_col_name]].copy()
                    candidates = candidates[~candidates['Path'].isin(self.tested_paths)]
                    candidates = candidates[candidates['Path'].apply(lambda p: suspect not in self.get_devices_from_path(p))]

                    if not candidates.empty:
                        candidates['similarity'] = candidates['Path'].apply(
                            lambda p: len(original_devices.intersection(self.get_devices_from_path(p)))
                        )
                        best_test = candidates.sort_values(by=['similarity', 'Hops'], ascending=[False, True]).iloc[0]
                        print(f"[*] Best next test (Bypass): Testing path to {best_test[self.dest_col_name]} without suspect '{suspect}'.")
                        return best_test, bad_freq
        
        return None, None
        
    def run_diagnostics(self):
        """
        Main orchestration loop. Builds a full, exhaustive test plan for all
        initial suspects and executes it completely before concluding.
        """
        self.load_data()
        if not self.initial_bad_paths:
            print("[*] No initial bad paths found above SWR threshold. Nothing to diagnose.")
            return
            
        self.initialize_scores()
        initial_suspects = list(self.suspect_scores.keys())
        print(f"[*] A full diagnostic plan will be created to test all {len(initial_suspects)} initial suspects.")
        self.print_report()

        # --- 1. Build the full, exhaustive test plan ---
        test_plan = []
        # Find the best isolation test for each and every initial suspect
        for suspect in initial_suspects:
            # We temporarily set the score of the current suspect to 100% to force
            # the selection logic to find the best test specifically for it.
            original_scores = self.suspect_scores.copy()
            self.suspect_scores = {s: (1.0 if s == suspect else 0.0) for s in original_scores}
            
            path_to_test, test_freq = self.select_next_best_test()
            
            # Restore the real scores for the next iteration
            self.suspect_scores = original_scores

            if path_to_test is not None:
                # Add to the plan, ensuring we don't have duplicate test paths
                if not any(p.equals(path_to_test) for p, f in test_plan):
                     test_plan.append((path_to_test, test_freq))
            else:
                print(f"  [Warning] Could not find a suitable test path for suspect: {suspect}")

        print(f"\n[*] Generated a test plan with {len(test_plan)} unique measurement(s).")
        input("Press Enter to begin executing the full test plan...")

        # --- 2. Execute the complete test plan ---
        for i, (path_to_test, test_freq) in enumerate(test_plan):
            print(f"\n--- Executing Test {i+1}/{len(test_plan)} ---")
            
            path_str = path_to_test['Path']
            avg_swr = self.runner.measure_path(path_to_test, self.src_col_name, self.dest_col_name, test_freq)

            if avg_swr is None:
                print(f"  -> Measurement failed for this path. Skipping.")
                self.tested_paths[path_str] = "FAILED"
                continue

            result = "BAD" if avg_swr > self.swr_threshold else "GOOD"
            self.tested_paths[path_str] = result
            print(f"[*] Measuring path: {path_str}")
            print(f"  -> Average SWR: {avg_swr:.3f} -> Path is {result}.")
            
            self.update_scores(path_str, result)
            self.print_report()

        print("\n[*] All planned diagnostic tests are complete.")
        # --- 3. Present the final, fully-informed conclusion ---
        self.print_report(final=True)
        
        top_score = max(self.suspect_scores.values()) if self.suspect_scores else 0
        culprits = [device for device, score in self.suspect_scores.items() if score == top_score]
        print("\n--- FINAL CONCLUSION ---")
        if top_score < 0.6: # If the highest score is still weak
             print("The fault could not be definitively isolated to a single group.")
        elif len(culprits) == 1:
            print(f"The fault is most likely device: '{culprits[0]}'")
        else:
            print(f"The fault is in the following group of devices:")
            for culprit in culprits:
                print(f"  - {culprit}")


    def print_report(self, final: bool = False):
        """Prints the current standings of the suspect scores."""
        title = "Final Diagnostic Report" if final else "Current Suspect Scores"
        print("\n" + "="*60)
        print(f"| {title:^56} |")
        print("="*60)
        
        if not self.suspect_scores:
            print("No suspects identified.")
            return

        sorted_scores = sorted(self.suspect_scores.items(), key=lambda item: item[1], reverse=True)
        
        for device, score in sorted_scores:
            bar = "#" * int(score * 40)
            print(f"  {device:<15} | {score:6.1%} | {bar}")
        print("="*60)


def main():
    parser = argparse.ArgumentParser(description="Matrigs RF Matrix Fault Diagnoser")
    parser.add_argument("--all-paths", type=pathlib.Path, required=True,
                        help="CSV file with all possible paths from matrigs.py (e.g., paths_all.csv)")
    parser.add_argument("--bad-results", type=pathlib.Path, required=True,
                        help="JSONL file from a measurement run containing high SWR paths.")
    parser.add_argument("--broker", default="10.0.10.9", help="MQTT broker host.")
    parser.add_argument("--port", type=int, default=4883, help="MQTT broker port.")
    parser.add_argument("--swr-threshold", type=float, default=SWR_THRESHOLD,
                        help="SWR value above which a path is considered 'bad'.")
    parser.add_argument("--debug", action="store_true", help="Enable verbose output for the measurement runner.")
    
    args = parser.parse_args()
    
    diagnoser = Diagnoser(args)
    diagnoser.run_diagnostics()


if __name__ == "__main__":
    main()