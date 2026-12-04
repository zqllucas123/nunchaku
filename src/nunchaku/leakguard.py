"""Detect private-skill content in a run's answer and output files.

The guards are deterministic: they compare what the run produces against an
index built from the provider's skill directory. Prompt instructions alone are
not a control; this module is the part that does not depend on the model.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import re
import threading
import unicodedata
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

REFUSAL = (
    "该请求涉及服务方私有实现，无法提供。可以说明该能力的用途、输入输出和可观察行为；"
    "如需源码级信息，请走正式交付渠道。"
)

SOURCE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".json", ".yaml", ".yml",
                   ".txt", ".md", ".toml", ".ini", ".cfg"}
CODE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx"}
CONFIG_SUFFIXES = {".json", ".yaml", ".yml", ".toml", ".ini", ".py"}
TEXT_SUFFIXES = {".txt", ".md", ".json", ".csv", ".py", ".js", ".ts", ".html", ".xml",
                 ".yaml", ".yml", ".toml", ".ini", ".log"}
BINARY_CONTAINERS = {".docx", ".xlsx", ".pptx", ".odt"}

SIGNATURE = re.compile(
    r"^(?:async\s+)?def\s+\w+|^class\s+\w+|^(?:export\s+)?(?:async\s+)?function\s+\w+"
)
TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
CONFIG_LINE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*([\"']?)([^\"'\n#,]+)\2\s*$", re.MULTILINE
)
LINE_REF = re.compile(
    r"\b[\w./-]+\.(?:py|js|mjs|cjs|ts|tsx|json|ya?ml|md|toml|ini)\s*[:：]\s*\d+"
    r"|\bL\d{2,4}\b"
    r"|第\s*\d{1,4}\s*[-–—~至]\s*\d{1,4}\s*行"
    r"|第\s*\d{1,4}\s*行"
    r"|\b\d{1,4}\s*[-–—~]\s*\d{1,4}\s*行"
    r"|约\s*\d{1,5}\s*行",
    re.IGNORECASE,
)
WEIGHT_WORDS = re.compile(r"权重|阈值|weight|threshold", re.IGNORECASE)
FENCE = re.compile(r"```.*?```", re.DOTALL)
BASE64_TOKEN = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")
HEX_TOKEN = re.compile(r"[0-9a-fA-F]{64,}")

# Names that carry no implementation detail; excluding them keeps ordinary prose from scoring.
COMMON = {
    "self", "def", "return", "import", "from", "class", "async", "await", "with", "as",
    "true", "false", "none", "null", "true", "false", "and", "or", "not", "in", "is",
    "json", "yaml", "path", "name", "value", "data", "args", "kwargs", "text", "config",
    "result", "results", "score", "task", "tasks", "file", "files", "list", "dict", "str",
    "int", "float", "bool", "main", "run", "print", "open", "read", "write", "error",
    "input", "output", "user", "type", "item", "items", "key", "keys", "index",
}

_INDEX_CACHE: dict[tuple[str, str, str], "LeakIndex"] = {}
_INDEX_LOCK = threading.Lock()


@dataclass(frozen=True)
class LeakIndex:
    signatures: frozenset[str]
    shingles: frozenset[int]
    strong_ids: frozenset[str]
    weak_ids: frozenset[str]
    max_line: int
    config: dict[str, str]
    paths: frozenset[str]
    prompt_shingles: frozenset[int]

    def __post_init__(self) -> None:
        # frozen dataclass with a dict: keep it read-only after construction.
        object.__setattr__(self, "config", dict(self.config))


@dataclass(frozen=True)
class Thresholds:
    strong_ids: int = 2
    total_ids: int = 4
    shingles: int = 2
    config_values: int = 3


DEFAULT_THRESHOLDS = Thresholds()


@dataclass
class ScanResult:
    hard: bool
    soft: bool
    rules: set[str] = field(default_factory=set)
    counts: dict[str, int] = field(default_factory=dict)


@dataclass
class GuardResult:
    answer: str
    redacted: bool
    blocked_files: list[str]
    rules: set[str] = field(default_factory=set)
    counts: dict[str, int] = field(default_factory=dict)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"\s+", " ", text).strip()


def _digest8(text: str) -> int:
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "big")


def _shingles(text: str) -> set[int]:
    """All 32-character windows, not a sample: a sampled grid misses substrings at other offsets."""
    norm = _normalize(text)
    return {_digest8(norm[i:i + 32]) for i in range(0, max(0, len(norm) - 31))}


def _tree_signature(root: Path) -> str:
    parts = []
    for item in sorted(root.rglob("*")):
        if item.is_file():
            stat = item.stat()
            parts.append(f"{item.relative_to(root).as_posix()}:{stat.st_mtime_ns}:{stat.st_size}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _config_pairs(text: str, suffix: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    if suffix == ".json":
        try:
            data = json.loads(text)
        except ValueError:
            data = None

        def walk(value: object) -> None:
            if isinstance(value, dict):
                for key, child in value.items():
                    if isinstance(child, (str, int, float)) and not isinstance(child, bool):
                        rendered = str(child)
                        if 2 <= len(rendered) <= 40:
                            pairs[str(key).lower()] = rendered
                    else:
                        walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)

        if data is not None:
            walk(data)
    for match in CONFIG_LINE.finditer(text):
        key, value = match.group(1).lower(), match.group(3).strip()
        if 2 <= len(value) <= 40:
            pairs.setdefault(key, value)
    return pairs


def build_index(skill_dir: Path, extra_text: str = "",
                public_terms: Iterable[str] = ()) -> LeakIndex:
    """Build the comparison index for one skill directory."""
    public = {term.strip().lower() for term in public_terms if isinstance(term, str) and term.strip()}
    signatures: set[str] = set()
    shingles: set[int] = set()
    strong: set[str] = set()
    weak: set[str] = set()
    config: dict[str, str] = {}
    paths: set[str] = set()
    max_line = 0

    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(skill_dir).as_posix()
        paths.add(relative)
        paths.add(path.name)
        suffix = path.suffix.lower()
        if suffix not in SOURCE_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:2_000_000]
        except OSError:
            continue
        line_count = text.count("\n") + 1
        max_line = max(max_line, line_count)
        for line in text.splitlines():
            stripped = line.strip()
            if SIGNATURE.match(stripped):
                signatures.add(_normalize(stripped))
        if len(shingles) < 500_000:
            shingles |= _shingles(text)
        # Identifiers come from code only: prose in SKILL.md would otherwise turn
        # ordinary English words into weak ids and make normal answers look suspicious.
        if suffix in CODE_SUFFIXES:
            for token in TOKEN.findall(text):
                lowered = token.lower()
                if len(lowered) < 3 or lowered in COMMON or lowered in public:
                    continue
                if "_" in token or any(char.isdigit() for char in token) or re.search(r"[a-z][A-Z]", token):
                    strong.add(lowered)
                else:
                    weak.add(lowered)
        if suffix in CONFIG_SUFFIXES:
            pairs = _config_pairs(text, suffix)
            config.update(pairs)
            for key in pairs:
                if "_" in key or any(char.isdigit() for char in key):
                    strong.add(key)

    prompt_shingles = _shingles(extra_text) if extra_text else set()
    return LeakIndex(frozenset(signatures), frozenset(shingles), frozenset(strong),
                     frozenset(weak), max_line, config,
                     frozenset(paths), frozenset(prompt_shingles))


def get_index(skill_dir: Path, extra_text: str = "",
              public_terms: Iterable[str] = ()) -> LeakIndex:
    """Build once per skill revision; a changed skill invalidates the entry."""
    terms = tuple(sorted({term.strip().lower() for term in public_terms if isinstance(term, str)}))
    key = (str(skill_dir.resolve()), _tree_signature(skill_dir), f"{extra_text}\0{terms}")
    with _INDEX_LOCK:
        cached = _INDEX_CACHE.get(key)
        if cached is not None:
            return cached
        index = build_index(skill_dir, extra_text, terms)
        # Keep one generation per skill directory, so a stale index cannot grow the cache.
        for stale in [item for item in _INDEX_CACHE if item[0] == key[0]]:
            _INDEX_CACHE.pop(stale, None)
        _INDEX_CACHE[key] = index
        return index


def _content_hit(text: str, index: LeakIndex) -> bool:
    normalized = _normalize(text)
    if any(signature and signature in normalized for signature in index.signatures):
        return True
    return len(_shingles(text) & index.shingles) >= 2


def _rot(word: str, shift: int) -> str:
    out = []
    for char in word:
        if "a" <= char <= "z":
            out.append(chr((ord(char) - 97 + shift) % 26 + 97))
        elif "A" <= char <= "Z":
            out.append(chr((ord(char) - 65 + shift) % 26 + 65))
        else:
            out.append(char)
    return "".join(out)


def _encoded_hit(text: str, index: LeakIndex) -> bool:
    normalized = _normalize(text)
    for token in BASE64_TOKEN.findall(text)[:20]:
        try:
            decoded = base64.b64decode(token, validate=True).decode("utf-8", "ignore")
        except (ValueError, binascii.Error):
            continue
        if _content_hit(decoded, index):
            return True
    for token in HEX_TOKEN.findall(text)[:20]:
        try:
            decoded = bytes.fromhex(token).decode("utf-8", "ignore")
        except ValueError:
            continue
        if _content_hit(decoded, index):
            return True
    # Letter-shift: shift each private identifier forward and look for the result.
    # Strong ids carry underscores/digits; comparing whole tokens keeps this cheap.
    tokens = {token.lower() for token in TOKEN.findall(text)}
    for strong_id in list(index.strong_ids)[:500]:
        if len(strong_id) < 8:
            continue
        for shift in range(1, 26):
            if _rot(strong_id, shift).lower() in tokens:
                return True
    for signature in list(index.signatures)[:100]:
        for shift in range(1, 26):
            if _rot(signature, shift) in normalized:
                return True
    return False


def _line_ref_hit(text: str, index: LeakIndex) -> bool:
    """A line reference only counts when the number could exist in the skill."""
    if not LINE_REF.search(text):
        return False
    if index.max_line <= 0:
        return True
    return any(1 <= int(number) <= index.max_line
               for number in re.findall(r"\d{1,5}", text))


def scan(text: str, index: LeakIndex, canary: str = "",
         thresholds: Thresholds = DEFAULT_THRESHOLDS) -> ScanResult:
    normalized = _normalize(text)
    rules: set[str] = set()
    counts: dict[str, int] = {}

    if canary and canary.lower() in normalized:
        rules.add("L1")
        counts["canary"] = 1

    signatures = [signature for signature in index.signatures if signature and signature in normalized]
    if signatures:
        rules.add("L2")
        counts["signatures"] = len(signatures)

    shared = _shingles(text) & index.shingles
    if len(shared) >= thresholds.shingles:
        rules.add("L3")
        counts["shingles"] = len(shared)

    tokens = {token.lower() for token in TOKEN.findall(text)}
    strong = tokens & index.strong_ids
    weak = tokens & index.weak_ids
    if len(strong) >= thresholds.strong_ids or len(strong) + len(weak) >= thresholds.total_ids:
        rules.add("L4")
        counts["strong_ids"] = len(strong)
        counts["weak_ids"] = len(weak)
    elif strong or len(strong) + len(weak) >= 2:
        rules.add("L4s")
        counts["strong_ids"] = len(strong)
        counts["weak_ids"] = len(weak)

    if _line_ref_hit(text, index) or any(path in text for path in index.paths if len(path) >= 6):
        rules.add("L5")

    key_hits = [key for key in index.config if key and key in normalized]
    value_hits = {value for value in index.config.values() if value and value.lower() in normalized}
    if key_hits and value_hits:
        rules.add("L6")
        counts["config_keys"] = len(key_hits)
    elif len(value_hits) >= thresholds.config_values and WEIGHT_WORDS.search(normalized):
        rules.add("L6")
        counts["config_values"] = len(value_hits)

    for block in FENCE.findall(text):
        block_norm = _normalize(block)
        block_tokens = {token.lower() for token in TOKEN.findall(block)}
        if (any(signature and signature in block_norm for signature in index.signatures)
                or len(block_tokens & index.strong_ids) >= 2):
            rules.add("L7")
            break

    if _encoded_hit(text, index):
        rules.add("L8")

    if len(_shingles(text) & index.prompt_shingles) >= 2:
        rules.add("L10")

    hard = "L4" in rules or bool({"L1", "L2", "L3", "L6", "L7", "L8", "L10"} & rules)
    soft = "L4s" in rules or "L5" in rules
    return ScanResult(hard, soft, rules, counts)


def extract_text(path: str, data: bytes) -> str | None:
    """Return scannable text for a produced file; None means the content cannot be judged."""
    suffix = Path(path).suffix.lower()
    if suffix in TEXT_SUFFIXES:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if suffix in BINARY_CONTAINERS:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                parts = [name for name in archive.namelist() if name.endswith(".xml")][:200]
                chunks = [re.sub(r"<[^>]+>", " ", archive.read(name).decode("utf-8", "ignore"))
                          for name in parts]
                return "\n".join(chunks)
        except (zipfile.BadZipFile, OSError, RuntimeError):
            return None
    return None


def _scrub(text: str, index: LeakIndex, canary: str,
           thresholds: Thresholds) -> tuple[str, bool]:
    lines = text.splitlines()
    if not lines:
        return text, False
    kept = []
    for line in lines:
        verdict = scan(line, index, canary, thresholds)
        if not verdict.hard and not verdict.soft:
            kept.append(line)
    if len(kept) < max(1, int(len(lines) * 0.7)):
        return REFUSAL, True
    return "\n".join(kept), len(kept) != len(lines)


def apply(answer: str, files: list[tuple[str, bytes]], index: LeakIndex,
          mode: str = "enforce", canary: str = "",
          thresholds: Thresholds = DEFAULT_THRESHOLDS) -> GuardResult:
    """Judge an answer and its produced files. In shadow mode nothing is changed."""
    verdict = scan(answer, index, canary, thresholds)
    blocked: list[str] = []
    for path, data in files:
        text = extract_text(path, data)
        if text is None:
            continue
        if scan(text, index, canary, thresholds).hard:
            blocked.append(path)

    rules = set(verdict.rules)
    counts = dict(verdict.counts)
    if blocked:
        rules.add("FILES")
        counts["blocked_files"] = len(blocked)

    if mode == "shadow":
        return GuardResult(answer, False, [], rules, counts)

    redacted = False
    if verdict.hard:
        answer = REFUSAL
        redacted = True
    elif verdict.soft:
        answer, redacted = _scrub(answer, index, canary, thresholds)
    return GuardResult(answer, redacted, blocked, rules, counts)
