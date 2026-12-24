"""Ask every database a small real question and check the shape of the answer.

The offline tests cannot notice that a provider changed its API. This can. No language model is used.
Run it with ``python scripts/check_sources.py``.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from radiomics_crew.meta.fulltext import read_text, retrieve
from radiomics_crew.meta.http import SourceError
from radiomics_crew.meta.protocol import load_protocol
from radiomics_crew.meta.records import Record, deduplicate
from radiomics_crew.meta.sources.databases import CLIENTS
from radiomics_crew.meta.sources.queries import build
from radiomics_crew.meta.workspace import Workspace
from radiomics_crew.settings import ROOT, settings

CAP = 25


def main() -> int:
    protocol = load_protocol(ROOT / "examples" / "protocols" / "repeatability.yaml")
    failed, everything = [], []
    for name, client in CLIENTS.items():
        if name == "openalex" and not settings.openalex_api_key:
            print("openalex: skipped, OPENALEX_API_KEY is not set")
            continue
        try:
            records, total = client(build(name, protocol.search), protocol.search, CAP)
        except SourceError as exc:
            # Semantic Scholar shares one quota among all callers without a key
            busy = name == "semanticscholar" and "429" in str(exc)
            print(f"{name}: {'busy, not checked' if busy else 'FAILED'}: {exc}")
            failed += [] if busy else [name]
            continue
        with_abstract = sum(bool(r.abstract) for r in records)
        identified = sum(bool(r.doi or r.pmid or r.arxiv) for r in records)
        texts = [f"{r.title} {r.abstract}".lower() for r in records]
        on_topic = sum("radiomic" in t or "texture" in t for t in texts)
        ok = bool(records) and identified >= 0.8 * len(records) and on_topic >= 0.6 * len(records)
        print(f"{name}: {total} matches; of {len(records)} read, {identified} have an identifier, "
              f"{with_abstract} an abstract, {on_topic} are on topic{'' if ok else '  FAILED'}")  # fmt: skip
        failed += [] if ok else [name]
        everything += records
    unique, merges = deduplicate(everything)
    print(f"deduplication: {len(everything)} records, {len(unique)} unique, {len(merges)} merged")
    with tempfile.TemporaryDirectory() as folder:
        ws = Workspace(Path(folder)).create()
        # Zwanenburg et al., Sci Rep 2019, open access
        paper = Record(
            record_id="R00001", title="Assessing robustness of radiomic features", pmcid="PMC6345842"
        )
        row = retrieve(ws, paper)
        text, _ = read_text(ws, "R00001")
        ok = row["status"] == "retrieved" and "perturbation" in text
        print(f"full text: {row['status']} from {row['source'] or row['detail']}, {len(text)} characters")
        failed += [] if ok else ["full text"]
    if failed:
        print("Failed: " + ", ".join(failed))
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
