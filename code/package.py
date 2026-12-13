"""Stage and verify the December submission archives after a clean scored run."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODE = ROOT / "code"
SECRET_PATTERNS = (
    re.compile(rb"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(rb"OPENAI_API_KEY\s*=\s*[^\s\r\n]+"),
)


def _safe_bytes(data: bytes, name: str) -> None:
    for pattern in SECRET_PATTERNS:
        if pattern.search(data):
            raise ValueError(f"Secret-like content in {name}; inspect and redact before packaging")


def _zip_directory(source: Path, destination: Path) -> list[str]:
    if not source.is_dir():
        raise FileNotFoundError(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    pending = destination.with_name(destination.name + ".pending")
    members = []
    with zipfile.ZipFile(pending, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source.rglob("*")):
            if not path.is_file():
                continue
            name = path.relative_to(source).as_posix()
            data = path.read_bytes()
            _safe_bytes(data, name)
            archive.writestr(name, data)
            members.append(name)
    with zipfile.ZipFile(pending) as archive:
        if archive.testzip() is not None or set(archive.namelist()) != set(members):
            raise ValueError(f"Invalid archive {pending}")
    os.replace(pending, destination)
    return members


def stage_code(run_dir: Path, stage: Path, allow_blocked: bool = False) -> list[str]:
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    verdicts = manifest["evaluator_verdicts"]
    if not allow_blocked and (verdicts.get("FAIL") or verdicts.get("WARN") or
                              manifest["incorrect_comparison_rationales"]):
        raise ValueError("Run has release blockers; fix source and rerun before packaging")
    if not allow_blocked and manifest["vision_mode"] != "api":
        raise ValueError("Submission requires visual results from the same API run")
    output = Path(manifest["output_csv"])
    if not output.is_absolute():
        output = ROOT / output
    if not output.is_file() or hashlib.sha256(output.read_bytes()).hexdigest() != manifest["output_sha256"]:
        raise ValueError("Run manifest does not match the output CSV")
    reports = {name: (CODE / "evaluation" / name) for name in ("evaluation.md", "usage_report.md")}
    for name, source in reports.items():
        if not source.is_file() or manifest["output_sha256"] not in source.read_text(encoding="utf-8"):
            raise ValueError(f"{name} is missing or belongs to a different output CSV")
    if stage.exists() and any(stage.iterdir()):
        raise ValueError(f"Stage must be new or empty: {stage}")
    stage.mkdir(parents=True, exist_ok=True)
    allowed_names = {"README.md", "requirements.txt", "media_observations.json", ".env.example"}
    for path in CODE.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(CODE)
        if path.suffix != ".py" and path.name not in allowed_names:
            continue
        if "__pycache__" in relative.parts:
            continue
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    for name, source in reports.items():
        target = stage / "evaluation" / name
        shutil.copy2(source, target)
    traces = sorted((run_dir / "scored-traces").glob("case_*.json"))
    if len(traces) != manifest["requests"]:
        raise ValueError(f"Expected {manifest['requests']} scored traces; found {len(traces)}")
    with output.open(encoding="utf-8", newline="") as stream:
        case_ids = {row["case_id"] for row in csv.DictReader(stream)}
    if {path.stem for path in traces} != case_ids:
        raise ValueError("Scored trace case IDs are incomplete")
    trace_stage = stage / "evaluation" / "traces"
    trace_stage.mkdir(parents=True, exist_ok=True)
    for trace in traces:
        shutil.copy2(trace, trace_stage / trace.name)
    (stage / "evaluation" / "run_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return [path.relative_to(stage).as_posix() for path in stage.rglob("*") if path.is_file()]


def package_chat(trace_dir: Path, log: Path, trace_zip: Path, chat_zip: Path) -> dict:
    trace_members = _zip_directory(trace_dir, trace_zip)
    if not trace_members:
        raise ValueError("No coding-agent traces were staged")
    data = log.read_bytes()
    _safe_bytes(data, log.name)
    pending = chat_zip.with_name(chat_zip.name + ".pending")
    with zipfile.ZipFile(pending, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("log.txt", data)
        archive.writestr("agent-trace.zip", trace_zip.read_bytes())
    with zipfile.ZipFile(pending) as archive:
        if archive.testzip() is not None or archive.namelist() != ["log.txt", "agent-trace.zip"]:
            raise ValueError("Invalid chat transcript archive")
    os.replace(pending, chat_zip)
    return {"trace_files": len(trace_members), "chat_members": ["log.txt", "agent-trace.zip"]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage and verify December challenge archives")
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--stage", type=Path, default=ROOT / "submission-stage" / "code")
    parser.add_argument("--code-zip", type=Path, default=ROOT / "code.zip")
    parser.add_argument("--allow-blocked", action="store_true", help="development archive only")
    parser.add_argument("--agent-trace-dir", type=Path,
                        help="finished coding-agent session exports staged under agent-trace/<tool>/")
    args = parser.parse_args()
    files = stage_code(args.run_dir, args.stage, args.allow_blocked)
    members = _zip_directory(args.stage, args.code_zip)
    if len(members) != len(files) or len([name for name in members if name.startswith("evaluation/traces/case_")]) != 500:
        raise ValueError("code.zip member coverage mismatch")
    result = {"code_zip": str(args.code_zip), "code_members": len(members)}
    if args.agent_trace_dir:
        result.update(package_chat(args.agent_trace_dir, ROOT / "log.txt",
                                   ROOT / "agent-trace.zip", ROOT / "chat_transcript.zip"))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
