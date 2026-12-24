"""Recognise the same radiomic feature under different names, using the IBSI codes."""

from __future__ import annotations

import re
from functools import lru_cache

import yaml

from ..settings import settings

_FAMILY = [
    ("GLCM", r"glcm|co-?occurrence|\bcm\b"),
    ("GLRLM", r"glrlm|run[- ]?length matri|\brlm\b"),
    ("GLSZM", r"glszm|size[- ]?zone matri|\bszm\b"),
    ("GLDZM", r"gldzm|distance[- ]?zone matri"),
    ("NGLDM", r"gldm|ngldm|(?:grey|gray)[- ]?level dependence matri"),
    ("NGTDM", r"ngtdm|ngldtm|(?:grey|gray)[- ]?tone difference"),
    ("shape", r"shape|morpholog"),
    ("intensity histogram", r"intensity histogram"),
    ("first-order", r"first[- _]?order|\bstat(?:istic)?s?\b|histogram|\bintensity\b"),
]


def _norm(text: str) -> str:
    text = text.lower().replace("grey", "gray").replace("normalised", "normalized")
    return re.sub(r"[^a-z0-9]", "", text)


@lru_cache(maxsize=1)
def _index() -> dict[tuple[str, str], dict]:
    out: dict[tuple[str, str], dict] = {}
    for e in yaml.safe_load((settings.knowledge_dir / "ibsi_features.yaml").read_text(encoding="utf-8")):
        for name in filter(None, (e["name"], e.get("pyradiomics"))):
            out[(e["family"], _norm(name))] = e
            if e.get("note", "").endswith("under firstorder"):
                out[("first-order", _norm(name))] = e
    return out


def family_of(text: str) -> str:
    return next((name for name, pattern in _FAMILY if re.search(pattern, text.lower())), "")


def identify(text: str) -> dict:
    """``{"family", "code", "name", "filter"}``; empty strings for what cannot be established.

    A bare name such as "entropy" exists in several families, so without a family it gets no code.
    """
    if not text.strip():
        return {"family": "", "code": "", "name": "", "filter": ""}
    low = text.lower()
    image = "wavelet" if "wavelet" in low else "LoG" if re.search(r"\blog\b|log-sigma|laplacian", low) else ""
    if not image and re.search(r"\boriginal", low):
        image = "none"
    family = family_of(
        re.sub(r"wavelet[-_ ]?[hl]{2,3}|log-sigma[-\w.]*?mm(?:-3d)?|original", " ", low).replace("_", " ")
    )
    words = re.split(r"[_\s:,/()\-]+", text)
    index = _index()
    if family:
        # The longest run of words that names a feature of this family
        for size in range(len(words), 0, -1):
            for i in range(len(words) - size + 1):
                entry = index.get((family, _norm("".join(words[i : i + size]))))
                if entry:
                    return {"family": family, "code": entry["code"], "name": entry["name"], "filter": image}
        return {"family": family, "code": "", "name": "", "filter": image}
    key = _norm(text)
    hits = {e["code"]: e for (_, n), e in index.items() if key and n.endswith(key)}
    if len(hits) == 1:
        entry = next(iter(hits.values()))
        return {"family": entry["family"], "code": entry["code"], "name": entry["name"], "filter": image}
    return {"family": "", "code": "", "name": "", "filter": image}
