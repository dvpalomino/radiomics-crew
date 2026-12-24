"""A review is a folder of plain files.

    protocol.yaml           the plan, written first and then locked
    protocol.lock.json      fingerprint, date and amendments
    search/                 one log entry per query, plus imported files
    records.jsonl           deduplicated records
    screening.jsonl         every reviewer's vote and the final decision
    fulltext/               text used for extraction; drop your own PDFs in fulltext/pdf
    extraction.jsonl        both extractions, the reconciled data and the quotation checks
    risk_of_bias.jsonl
    human/                  CSV files a person edits; they always win over the agents
    results/                effects, models, figures, report
    log.jsonl               what happened and when

JSONL files are append-only and the last line for a key wins, so an interrupted run resumes without
repeating finished work and the history of every decision is kept.
"""

from __future__ import annotations

import csv
import json
import threading
from pathlib import Path

from .protocol import Protocol, load_protocol, now


class WorkspaceError(RuntimeError):
    """A problem the user can fix; the message says how."""


HUMAN_FILES = {
    "screening.csv": ["record_id", "stage", "decision", "criterion", "reason", "reviewer"],
    "extraction.csv": ["effect_id", "action", "field", "value", "reason", "reviewer"],
    "risk_of_bias.csv": ["study_id", "domain", "judgement", "reason", "reviewer"],
    "certainty.csv": ["outcome_id", "domain", "downgrade", "reason", "reviewer"],
    "study_links.csv": ["record_id", "same_study_as", "reason", "reviewer"],
}


class Workspace:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._lock = threading.Lock()

    # -- structure ---------------------------------------------------------------------------
    def create(self) -> Workspace:
        for sub in ("search/imports", "fulltext/pdf", "human", "results"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        for name, header in HUMAN_FILES.items():
            path = self.root / "human" / name
            if not path.exists():
                path.write_text(",".join(header) + "\n", encoding="utf-8")
        return self

    def path(self, *parts: str) -> Path:
        return self.root.joinpath(*parts)

    # -- protocol ----------------------------------------------------------------------------
    def protocol(self, *, require_lock: bool = True) -> Protocol:
        path = self.path("protocol.yaml")
        if not path.exists():
            raise WorkspaceError(f"No protocol in {self.root}. Create one with: meta init {self.root}")
        protocol = load_protocol(path)
        if require_lock:
            lock = self.lock_info()
            if not lock:
                raise WorkspaceError(f"Review the protocol and lock it first: meta lock {self.root}")
            if lock["sha256"] != protocol.digest():
                raise WorkspaceError(
                    "protocol.yaml changed after it was locked. Undo the change, or record it as an "
                    f"amendment: meta amend {self.root} --reason '...'"
                )
        return protocol

    def lock_info(self) -> dict | None:
        path = self.path("protocol.lock.json")
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def lock(self, reason: str | None = None) -> dict:
        protocol = self.protocol(require_lock=False)
        info, digest = self.lock_info(), protocol.digest()
        if info is None:
            info = {"sha256": digest, "locked_at": now(), "amendments": []}
        elif info["sha256"] == digest:
            return info
        elif not reason:
            raise WorkspaceError("The protocol is already locked. An amendment needs a --reason.")
        else:
            info["amendments"].append(
                {"at": now(), "reason": reason, "from": info["sha256"], "to": digest, "stage": self.stage()}
            )
            info["sha256"] = digest
        self.write_json("protocol.lock.json", info)
        self.log("protocol", "amended" if reason and info["amendments"] else "locked", sha256=digest)
        return info

    def stage(self) -> str:
        """Furthest stage with data, so an amendment records how much was already known."""
        for name, label in (
            ("results/results.json", "after synthesis"),
            ("extraction.jsonl", "after extraction"),
            ("screening.jsonl", "after screening"),
            ("records.jsonl", "after search"),
        ):
            if self.path(name).exists():
                return label
        return "before search"

    # -- storage -----------------------------------------------------------------------------
    def append(self, name: str, row: dict) -> None:
        with self._lock:
            self._drop_partial_line(self.path(name))
            with self.path(name).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    @staticmethod
    def _drop_partial_line(path: Path) -> None:
        """Remove a last line cut short by a crash, so the next row does not get glued to it."""
        if not path.exists() or path.stat().st_size == 0:
            return
        with path.open("rb+") as fh:
            fh.seek(-1, 2)
            if fh.read(1) == b"\n":
                return
            fh.seek(0)
            fh.truncate(fh.read().rfind(b"\n") + 1)

    def rows(self, name: str) -> list[dict]:
        path = self.path(name)
        if not path.exists():
            return []
        out = []
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as exc:
                if i == len(lines) - 1:
                    continue  # the process died while writing the last line; that item is redone
                raise WorkspaceError(f"{path} is damaged at line {i + 1}: {exc}") from exc
        return out

    def latest(self, name: str, *key: str) -> dict:
        """Last row per key. A single key field gives scalar keys, several give tuples."""
        out = {}
        for row in self.rows(name):
            k = tuple(row[f] for f in key)
            out[k[0] if len(k) == 1 else k] = row
        return out

    def rewrite(self, name: str, rows: list[dict]) -> None:
        text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        tmp = self.path(name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(self.path(name))

    def write_json(self, name: str, payload) -> Path:
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return path

    def read_json(self, name: str):
        path = self.path(name)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def write_csv(self, name: str, rows: list[dict], header: list[str] | None = None) -> Path:
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        header = header or list(dict.fromkeys(k for r in rows for k in r))
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, header, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        return path

    def human(self, name: str) -> list[dict]:
        path = self.path("human", name)
        if not path.exists():
            return []
        with path.open(newline="", encoding="utf-8-sig") as fh:  # Excel writes a BOM
            sample = fh.readline()
            fh.seek(0)
            delimiter = ";" if sample.count(";") > sample.count(",") else ","  # Spanish-locale Excel
            reader = csv.DictReader(fh, delimiter=delimiter)
            missing = set(HUMAN_FILES[name]) - set(reader.fieldnames or [])
            if missing:
                raise WorkspaceError(f"human/{name} lacks column(s): {', '.join(sorted(missing))}")
            return [
                {k: (v or "").strip() for k, v in row.items() if k} for row in reader if any(row.values())
            ]

    def log(self, stage: str, event: str, **detail) -> None:
        self.append("log.jsonl", {"at": now(), "stage": stage, "event": event, **detail})
