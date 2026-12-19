"""Run the synthetic batch in an isolated directory and check replay."""

import sys

sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from common import *

STEPS = "watch_inventory watermark_and_query_auditor delta_dedup_and_lifecycle alert_and_evidence_reconciler contract_compiler consistency_auditor".split()


class Demo:
    def __init__(self, base, stdlib=False):
        self.base = Path(base)
        self.i = self.base / "input"
        self.w = self.base / "work"
        self.o = self.base / "output"
        self.stdlib = stdlib
        shutil.copytree(ROOT / "examples/minimal_case", self.i)
        self.replay = load(ROOT / "examples/minimal_case_replay.json")

    def call(self, step, *extra, code=0):
        script = STEPS[step - 1] if isinstance(step, int) else step
        args = [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / (script + ".py")),
            "--work",
            str(self.w),
        ]
        if step in (1, 5, 6):
            args += ["--case", str(self.i / "case.json"), "--output", str(self.o)]
        if step == 1:
            args += ["--input", str(self.i)]
        if self.stdlib:
            args += ["--stdlib-only"]
        proc = subprocess.run(
            args + list(extra), capture_output=True, text=True, timeout=100
        )
        require(
            proc.returncode == code,
            f"{script} expected {code}, got {proc.returncode} "
            + proc.stdout
            + proc.stderr,
        )
        return proc.stdout

    def prepare(self):
        self.call(1)
        inv = load(self.w / "watch_inventory.json")
        # Rebind anchors when a test adds a local feed.
        by_hash = {x["asset_id"].split("_")[-1]: x["asset_id"] for x in inv["assets"]}
        by_rec = {
            (r["source_asset_id"], r["title"]): r["anchor"] for r in inv["records"]
        }
        replay = json.loads(
            re.sub(
                r"F\d+_([a-f0-9]{7})",
                lambda m: by_hash.get(m[1], m[0]),
                dump(self.replay),
            )
        )
        self.plan = replay["watch_plan"]
        self.payload = replay["alert_payload"]
        for x in self.payload["alert_rationales"]:
            a = x["evidence_anchor"]
            x["evidence_anchor"] = by_rec.get((a.split(":")[0], x["evidence_quote"]), a)
        write(self.w / "draft.md", replay["draft"])
        write(self.w / "watch_plan.json", self.plan)

    def delta(self):
        self.call(2)
        self.call(3)
        self.call(3, "--rollback-verify")
        return load(self.w / "delta_dedup_results.json")

    def finish(self, *projection):
        write(self.w / "alert_payload.json", self.payload)
        self.call(4)
        self.call(5, "--append-missing-claims", *projection)
        require(
            load(self.o / "result.json").get("status", "partial")
            not in ("complete", "completed", "success"),
            "early promotion",
        )
        self.call(6)
        return load(self.o / "result.json")

    def run(self):
        self.prepare()
        d = self.delta()
        result = self.finish()
        require(
            result["status"] == "complete"
            and len(load(self.w / "gate_report.json")["gates_passed"]) == 8,
            "audit",
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-I", str(self.o / "repro_watch_run.py")],
            capture_output=True,
            text=True,
            check=True,
        )
        require(digest(d) in proc.stdout, "replay")
        return dict(
            fingerprint=digest(
                [result, d, load(self.o / "next_watermark_snapshot.json")]
            ),
            raw=len(load(self.w / "watch_inventory.json")["records"]),
            works=len(d["clusters"]),
            alerts=len(result["incremental_alerts"]),
            pending=len(result["pending_review"]),
            gates=8,
            status=result["status"],
        )


def main():
    p = BatchParser()
    p.add_argument("--stdlib-only", action="store_true")
    a = p.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        print(dump(Demo(Path(tmp).resolve(), a.stdlib_only).run()))


if __name__ == "__main__":
    execute(main)
