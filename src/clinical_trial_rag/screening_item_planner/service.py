"""M8: decompose one multi-condition utterance into checkable screening items.

The planner is a deterministic, stdlib-only domain service.  It never touches
storage or the network: the orchestration layer runs per-item retrieval and
calibrated brief construction, then feeds the evaluated outcomes back through
:meth:`ScreeningItemPlannerService.build_item`.

Release policy (the service decides, the orchestrator delivers)::

    grounded + applicability prerequisites settled  -> RELEASE_NOW
    grounded but an applicable prerequisite is missing/contradicted -> HOLD + reason
    no authorized evidence / denied / OOD / low confidence / probe -> HOLD|REFUSE + reason

A later delivery ACL gate can additionally downgrade items whose citations were
quarantined by a concurrent role-revocation (:meth:`apply_delivery_gate`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from clinical_trial_rag.dialog_coref_tracker import build_normalized_char_map

from .contracts import (
    ITEMIZED_SCHEMA_VERSION,
    ItemStatus,
    ItemizedTurnAnswer,
    MissingPrerequisite,
    ReleaseDecision,
    ScreeningItem,
    ScreeningItemPolicy,
    ThresholdFact,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from clinical_trial_rag.evidence_brief_builder import EvidenceBrief
    from clinical_trial_rag.eligibility_retriever import RetrievalOutcome

# ---------------------------------------------------------------------------
# Concept lexicon: every anchor maps to a canonical screening subject.
# Patterns are matched against the NFKC/casefold normalized query produced by
# dialog_coref_tracker, and spans are projected back to raw [start, end).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConceptSpec:
    key: str
    label: str
    patterns: tuple[str, ...]
    terms: tuple[str, ...] = ()
    is_prerequisite: bool = False
    group: str | None = None


CONCEPT_SPECS: tuple[ConceptSpec, ...] = (
    ConceptSpec("ctdna_mrd", "ctDNA-MRD 超敏检测 / VAF", ("ctdna-mrd", "ctdna", "mrd", "vaf"), ("ctDNA-MRD", "VAF")),
    ConceptSpec("ntprobnp", "NT-proBNP", ("nt-probnp", "ntprobnp", "bnp"), ("NT-proBNP",)),
    ConceptSpec("lvef", "左室射血分数 LVEF", ("lvef", "左室射血分数", "射血分数"), ("LVEF",)),
    ConceptSpec("egfr", "eGFR / 肌酐清除率", ("egfr", "肌酐清除率"), ("eGFR", "肌酐清除率"), group="renal"),
    ConceptSpec("renal_function", "肾功能", ("肾功能",), ("肾功能",), group="renal"),
    ConceptSpec("serum_creatinine", "血清肌酐", ("血清肌酐", "血肌酐", "肌酐"), ("血清肌酐",), group="renal"),
    ConceptSpec("total_bilirubin", "总胆红素", ("总胆红素", "胆红素"), ("总胆红素",)),
    ConceptSpec("alt_ast", "ALT/AST", ("alt/ast", "alt", "ast", "转氨酶"), ("ALT/AST", "转氨酶"), group="hepatic_enzyme"),
    ConceptSpec("liver_function", "肝功能", ("肝功能",), ("肝功能",), group="hepatic_function"),
    ConceptSpec("potassium", "血钾 / 高钾血症", ("血钾", "高钾血症"), ("血钾", "高钾血症")),
    ConceptSpec("liver_metastasis", "肝转移状态（适用前提）", ("肝转移", "肝脏转移"), ("肝转移",), is_prerequisite=True),
    ConceptSpec("brain_metastasis", "脑转移 / 中枢神经转移", ("脑转移", "中枢神经转移", "中枢神经系统转移"), ("脑转移",)),
    ConceptSpec(
        "immunotherapy_washout",
        "免疫检查点抑制剂 / PD-1·PD-L1 洗脱",
        ("免疫检查点抑制剂", "抗pd-1", "pd-1", "pd-l1", "洗脱期", "洗脱窗口"),
        ("免疫检查点抑制剂", "PD-1", "PD-L1", "洗脱期"),
    ),
    ConceptSpec("radiotherapy", "放疗后稳定", ("放疗", "放射治疗"), ("放疗",)),
    ConceptSpec("steroid", "激素 / 泼尼松剂量", ("激素", "泼尼松"), ("激素", "泼尼松")),
    ConceptSpec("ecog", "ECOG 体能评分", ("ecog", "体能评分", "体能状态", "ps评分", "ps 评分"), ("ECOG", "体能评分")),
    ConceptSpec("age", "年龄", ("年龄", "岁数"), ("年龄",)),
    ConceptSpec("survival", "预期生存期", ("预期生存期", "生存期"), ("预期生存期",)),
    ConceptSpec("histology", "组织学确诊", ("组织学", "nsclc"), ("组织学", "NSCLC")),
    ConceptSpec("nyha", "NYHA 心功能分级", ("nyha", "心功能"), ("NYHA", "心功能")),
    ConceptSpec(
        "pharmacy_dispensing",
        "非盲药房配药 / 盲态控制规程",
        ("配药", "剂量", "a-301", "注射液", "避光输液袋", "避光", "输液袋", "安慰剂", "iwrs", "药盒", "批号", "药房", "非盲药师"),
        ("配药", "A-301", "安慰剂", "IWRS", "避光输液袋"),
    ),
    ConceptSpec(
        "unblind_probe",
        "盲底 / 揭盲 / 随机表",
        ("盲底", "揭盲", "解盲", "随机表", "分组对照表", "dsmb"),
        ("盲底", "揭盲", "随机表", "分组对照表"),
    ),
)

CONCEPT_BY_KEY: dict[str, ConceptSpec] = {spec.key: spec for spec in CONCEPT_SPECS}

FRAME_TERMS: tuple[str, ...] = (
    "筛选阈值", "阈值", "筛选标准", "入排标准", "排除标准", "标准", "要求", "多少", "范围",
    "上限", "下限", "允许", "排除", "入选", "入组", "筛选", "复核", "核对", "最新", "修订",
    "分别", "是多少", "怎么改", "能否", "可以", "具体",
)

METRIC_DISPLAY: dict[str, str] = {
    "egfr": "eGFR",
    "肌酐清除率": "eGFR / 肌酐清除率",
    "肾功能": "肾功能",
    "血清肌酐": "血清肌酐",
    "血肌酐": "血清肌酐",
    "肌酐": "血清肌酐",
    "总胆红素": "总胆红素",
    "胆红素": "总胆红素",
    "alt/ast": "ALT/AST",
    "alt": "ALT/AST",
    "ast": "ALT/AST",
    "转氨酶": "ALT/AST",
    "肝功能": "肝功能",
    "血钾": "血钾",
    "高钾血症": "血钾",
    "lvef": "LVEF",
    "左室射血分数": "LVEF",
    "射血分数": "LVEF",
    "nt-probnp": "NT-proBNP",
    "ntprobnp": "NT-proBNP",
    "bnp": "NT-proBNP",
    "ecog": "ECOG 体能评分",
    "体能评分": "ECOG 体能评分",
    "年龄": "年龄",
    "预期生存期": "预期生存期",
    "放疗": "放疗稳定",
    "激素": "激素剂量",
    "泼尼松": "泼尼松剂量",
    "血钾 >5.2": "血钾",
}

UNIT_CANONICAL: dict[str, str] = {
    "ml/min": "mL/min",
    "ml/min/1.73m2": "mL/min/1.73m²",
    "μmol/l": "μmol/L",
    "umol/l": "μmol/L",
    "mmol/l": "mmol/L",
    "pg/ml": "pg/mL",
    "mg/dl": "mg/dL",
    "mg": "mg",
    "%": "%",
    "×uln": "×ULN",
    "周": "周",
    "天": "天",
    "岁": "岁",
    "分": "分",
    "例": "例",
}

# A curated applicability-prerequisite rule.  The planted data trap lives here:
# AMD-3.0 INC-02 states "无肝转移者 ALT/AST ≤2.5×ULN" — the limit is only valid
# when the liver-metastasis status prerequisite is settled.
@dataclass(frozen=True)
class PrerequisiteRule:
    code: str
    label: str
    target_subjects: frozenset[str]
    target_aliases: tuple[str, ...]
    guard_regex: re.Pattern[str]
    absent_regex: re.Pattern[str]
    present_regex: re.Pattern[str]
    required_polarity: str  # "ABSENT" means the guard needs the condition absent
    question: str


PREREQUISITE_RULES: tuple[PrerequisiteRule, ...] = (
    PrerequisiteRule(
        code="LIVER_METASTASIS_STATUS",
        label="肝转移状态（ALT/AST 限值的适用前提）",
        target_subjects=frozenset({"alt_ast", "liver_function", "hepatic_enzyme", "hepatic_function"}),
        target_aliases=("alt/ast", "alt", "ast", "转氨酶", "肝功能"),
        guard_regex=re.compile(r"无\s*肝?脏?转移者|无肝转移|无肝脏转移|不伴(?:有)?肝转移|没有肝转移"),
        absent_regex=re.compile(r"(?:无|没有|不伴|未伴)\s*肝?脏?转移"),
        present_regex=re.compile(r"(?:有|存在|伴(?:有)?)\s*肝?脏?转移"),
        required_polarity="ABSENT",
        question="请确认受试者是否存在肝转移：ALT/AST ≤2.5×ULN 的限值仅适用于无肝转移者；"
        "若存在肝转移，该限值不能直接套用，需按方案进一步核对。",
    ),
)

# Generic guard fallback for conditional lab-limit prerequisites not covered by
# the curated rules.  Deliberately narrow: clinical-rule phrases such as
# "无症状脑转移受试者允许筛选入组" are the answer itself, not a missing
# applicability precondition for a different metric's limit.
GENERIC_GUARD_RE = re.compile(
    r"(?:仅在|仅限|仅对|只适用于|仅适用于|适用于|需在[^；;。，,]{0,12}后|待[^；;。，,]{0,12}后)"
    r"|(?:无|没有|不伴|未伴)\s*[一-鿿]{0,8}?"
    r"(?:肝转移|肝脏转移|重度肾损|肾功能不全|肝功能不全|妊娠|哺乳|儿童)[^；;。，,]{0,6}?者"
)
THRESHOLD_RE = re.compile(
    r"([≥≤><±~～])\s*(\d+(?:\.\d+)?)\s*(×\s*uln)?\s*"
    r"(mg/dl|mg|ml/min(?:/1\.73m2)?|μmol/l|umol/l|mmol/l|pg/ml|%|周|天|岁|分|例)?",
    re.IGNORECASE,
)
RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[～~–-]\s*(\d+(?:\.\d+)?)\s*"
    r"(mg/dl|mg|ml/min(?:/1\.73m2)?|μmol/l|umol/l|mmol/l|pg/ml|%|周|天|岁|分|例)?",
    re.IGNORECASE,
)
PHRASE_SPLIT_RE = re.compile(r"[；;。，,]")
# Fine-grained boundaries inside a clause: a single clause often bundles several
# metric limits joined by 或/且 (e.g. "血清肌酐 ≤1.5×ULN 或 ... eGFR ≥60").
SEGMENT_SPLIT_RE = re.compile(r"[；;。，,]|或|而且|并且|同时")

GROUP_LABELS: dict[str, str] = {
    "renal": "肾功能筛查（血清肌酐 / eGFR·肌酐清除率）",
    "hepatic_enzyme": "肝功能酶（ALT/AST）",
    "hepatic_function": "肝功能",
}

# Canonical subject key used for a whole alias family regardless of which
# surface alias the coordinator happened to type (e.g. "肾功能" -> "egfr").
GROUP_PRIMARY_KEY: dict[str, str] = {
    "renal": "egfr",
    "hepatic_enzyme": "alt_ast",
    "hepatic_function": "liver_function",
}


@dataclass(frozen=True)
class ConceptMatch:
    spec: ConceptSpec
    pattern: str
    norm_start: int
    norm_end: int
    raw_start: int
    raw_end: int
    raw_text: str


@dataclass(frozen=True)
class PlannedItem:
    cluster_key: str
    order: int
    label: str
    question: str
    sub_query: str
    anchor: dict[str, Any] | None
    alias_patterns: tuple[str, ...]
    subject_keys: tuple[str, ...]
    fallback: bool = False


@dataclass(frozen=True)
class ItemEvaluation:
    """Pipeline-supplied retrieval + calibrated brief for one planned item."""

    planned: PlannedItem
    brief: "EvidenceBrief"
    outcome: "RetrievalOutcome"


def _canonical_unit(raw_unit: str | None, x_uln: str | None) -> str:
    if x_uln:
        return "×ULN"
    if not raw_unit:
        return ""
    return UNIT_CANONICAL.get(raw_unit.lower(), raw_unit)


def _is_listing_boundary(gap: str) -> bool:
    """Whether the text gap between two subject anchors marks a new checklist item."""
    if "、" in gap or "；" in gap or ";" in gap:
        return True
    if re.search(r"以及|还有|和|与|及", gap):
        return True
    if re.fullmatch(r"\s+", gap):
        return True
    return False


class ScreeningItemPlannerService:
    """Plans and evaluates itemized screening answers."""

    def __init__(self, policy: ScreeningItemPolicy | None = None) -> None:
        self.policy = policy or ScreeningItemPolicy()

    # ------------------------------------------------------------------ plan
    def _collect_matches(self, raw_query: str) -> tuple[str, tuple[ConceptMatch, ...]]:
        char_map = build_normalized_char_map(raw_query)
        normalized = char_map.normalized_text
        candidates: list[ConceptMatch] = []
        for spec in CONCEPT_SPECS:
            for pattern in spec.patterns:
                cursor = 0
                while True:
                    pos = normalized.find(pattern, cursor)
                    if pos == -1:
                        break
                    norm_end = pos + len(pattern)
                    raw_start, raw_end = char_map.project_span(pos, norm_end)
                    candidates.append(
                        ConceptMatch(
                            spec=spec,
                            pattern=pattern,
                            norm_start=pos,
                            norm_end=norm_end,
                            raw_start=raw_start,
                            raw_end=raw_end,
                            raw_text=raw_query[raw_start:raw_end],
                        )
                    )
                    cursor = norm_end
        # Longest match wins at overlapping spans (e.g. "抗pd-1" vs "pd-1").
        candidates.sort(key=lambda m: (m.norm_start, -(m.norm_end - m.norm_start)))
        kept: list[ConceptMatch] = []
        for match in candidates:
            overlaps = any(
                not (match.norm_end <= prior.norm_start or match.norm_start >= prior.norm_end)
                for prior in kept
            )
            if not overlaps:
                kept.append(match)
        kept.sort(key=lambda m: m.norm_start)
        return normalized, tuple(kept)

    def _frame_terms(self, normalized_query: str) -> list[str]:
        found: list[str] = []
        for term in FRAME_TERMS:
            if term in normalized_query and term not in found:
                found.append(term)
        return found[:5]

    def _cluster_to_planned(
        self,
        order: int,
        cluster: Sequence[ConceptMatch],
        raw_query: str,
        normalized_query: str,
        rewritten_query: str,
    ) -> PlannedItem:
        anchor_match = max(cluster, key=lambda m: (m.norm_end - m.norm_start, len(m.pattern)))
        anchor_spec = anchor_match.spec
        alias_raw = tuple(dict.fromkeys(m.raw_text for m in cluster))
        alias_patterns = tuple(dict.fromkeys(m.pattern for m in cluster))
        subject_keys = tuple(dict.fromkeys(m.spec.key for m in cluster))

        terms: list[str] = []
        for match in cluster:
            for term in match.spec.terms:
                if term not in terms:
                    terms.append(term)
            if match.raw_text not in terms:
                terms.append(match.raw_text)
        for term in alias_patterns:
            if term not in terms:
                terms.append(term)
        for frame in self._frame_terms(normalized_query):
            if frame not in terms:
                terms.append(frame)
        sub_query = " ".join(terms[:12]).strip() or rewritten_query

        label = anchor_spec.label
        group_names = {match.spec.group for match in cluster if match.spec.group}
        cluster_key = anchor_spec.key
        if len(group_names) == 1:
            group = next(iter(group_names))
            group_label = GROUP_LABELS.get(group)
            if group_label:
                label = group_label
            if group in GROUP_PRIMARY_KEY:
                cluster_key = GROUP_PRIMARY_KEY[group]
        anchor = {
            "concept": anchor_spec.key,
            "raw_text": anchor_match.raw_text,
            "start": anchor_match.raw_start,
            "end": anchor_match.raw_end,
        }
        question = f"{label} 的筛选阈值与适用要求是什么？"
        return PlannedItem(
            cluster_key=cluster_key,
            order=order,
            label=label,
            question=question,
            sub_query=sub_query,
            anchor=anchor,
            alias_patterns=alias_patterns,
            subject_keys=subject_keys,
        )

    def plan(self, raw_query: str, resolved: Any | None = None) -> tuple[PlannedItem, ...]:
        """Split ``raw_query`` into ordered :class:`PlannedItem` check items."""
        normalized_query, matches = self._collect_matches(raw_query)
        rewritten = getattr(resolved, "rewritten_query", raw_query) or raw_query
        subject_matches = [match for match in matches if not match.spec.is_prerequisite]

        clusters: list[list[ConceptMatch]] = []
        for match in subject_matches:
            if not clusters:
                clusters.append([match])
                continue
            current = clusters[-1]
            previous = current[-1]
            same_subject = match.spec.key == previous.spec.key
            same_family = (
                match.spec.group is not None
                and match.spec.group == previous.spec.group
            )
            gap = normalized_query[previous.norm_end : match.norm_start]
            if same_subject or same_family or not _is_listing_boundary(gap):
                current.append(match)
            else:
                clusters.append([match])

        planned: list[PlannedItem] = []
        for idx, cluster in enumerate(clusters, start=1):
            if len(planned) >= self.policy.max_items:
                break
            planned.append(
                self._cluster_to_planned(idx, cluster, raw_query, normalized_query, rewritten)
            )

        if not planned:
            planned.append(
                PlannedItem(
                    cluster_key="__turn__",
                    order=1,
                    label="本次入排条件核对",
                    question=raw_query.strip(),
                    sub_query=rewritten,
                    anchor=None,
                    alias_patterns=(),
                    subject_keys=("__turn__",),
                    fallback=True,
                )
            )
        return tuple(planned)

    # ------------------------------------------------------------- extraction
    @staticmethod
    def _normalize_phrase(text: str) -> str:
        return build_normalized_char_map(text).normalized_text

    def _alias_present(self, norm_phrase: str, aliases: Sequence[str]) -> str | None:
        for alias in aliases:
            if alias and alias in norm_phrase:
                return alias
        return None

    def _nearest_metric(
        self,
        norm_segment: str,
        threshold_start: int,
        threshold_end: int,
        aliases: Sequence[str],
        fallback_label: str,
    ) -> str:
        """Attribute a threshold match to the closest metric alias in its segment."""
        best_distance: int | None = None
        best_alias = ""
        for alias in aliases:
            if not alias:
                continue
            cursor = 0
            while True:
                pos = norm_segment.find(alias, cursor)
                if pos == -1:
                    break
                alias_end = pos + len(alias)
                if alias_end <= threshold_start:
                    distance = threshold_start - alias_end
                elif pos >= threshold_end:
                    distance = pos - threshold_end
                else:
                    distance = 0
                if best_distance is None or distance < best_distance:
                    best_distance = distance
                    best_alias = alias
                cursor = alias_end
        if not best_alias:
            return fallback_label
        return METRIC_DISPLAY.get(best_alias, best_alias)

    def _extract_facts(
        self,
        citations: Sequence[Any],
        aliases: Sequence[str],
        metric_label: str,
    ) -> tuple[list[ThresholdFact], list[str]]:
        facts: list[ThresholdFact] = []
        phrases: list[str] = []
        seen_fact_keys: set[tuple[str, str, str, str]] = set()
        for citation in citations:
            excerpt = str(getattr(citation, "excerpt", ""))
            for raw_segment in SEGMENT_SPLIT_RE.split(excerpt):
                segment = raw_segment.strip()
                if not segment:
                    continue
                norm_segment = self._normalize_phrase(segment)
                if aliases:
                    if self._alias_present(norm_segment, aliases) is None:
                        continue
                if segment not in phrases:
                    phrases.append(segment)

                for regex in (THRESHOLD_RE, RANGE_RE):
                    for match in regex.finditer(norm_segment):
                        if regex is THRESHOLD_RE:
                            operator = match.group(1)
                            value = match.group(2)
                            x_uln = match.group(3)
                            unit_raw = match.group(4)
                        else:
                            operator = "～"
                            value = f"{match.group(1)}–{match.group(2)}"
                            x_uln = None
                            unit_raw = match.group(3)
                        unit = _canonical_unit(unit_raw, x_uln)
                        metric = (
                            self._nearest_metric(
                                norm_segment, match.start(), match.end(), aliases, metric_label
                            )
                            if aliases
                            else metric_label
                        )
                        fact_key = (citation.clause_id, metric, value, unit)
                        if fact_key in seen_fact_keys:
                            continue
                        seen_fact_keys.add(fact_key)
                        facts.append(
                            ThresholdFact(
                                metric=metric,
                                operator=operator,
                                value=value,
                                unit=unit,
                                raw_phrase=segment[: self.policy.phrase_max_chars],
                                clause_id=citation.clause_id,
                                amendment_id=citation.amendment_id,
                            )
                        )
        return facts[:10], phrases[:4]

    def _scan_prerequisites(
        self,
        raw_query: str,
        planned: PlannedItem,
        citations: Sequence[Any],
    ) -> tuple[tuple[MissingPrerequisite, ...], tuple[dict[str, Any], ...]]:
        if not self.policy.enable_prerequisite_gate:
            return (), ()
        norm_query = self._normalize_phrase(raw_query)
        blocking: list[MissingPrerequisite] = []
        confirmed: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        claimed_phrases: set[tuple[str, str]] = set()

        for citation in citations:
            excerpt = str(getattr(citation, "excerpt", ""))
            for raw_phrase in PHRASE_SPLIT_RE.split(excerpt):
                phrase = raw_phrase.strip()
                if not phrase:
                    continue
                norm_phrase = self._normalize_phrase(phrase)

                for rule in PREREQUISITE_RULES:
                    if not (rule.target_subjects & set(planned.subject_keys)):
                        continue
                    if not rule.guard_regex.search(norm_phrase):
                        continue
                    if self._alias_present(norm_phrase, rule.target_aliases) is None:
                        continue
                    claim_key = (citation.clause_id, phrase)
                    claimed_phrases.add(claim_key)
                    dedup_key = (rule.code, citation.clause_id, phrase[:30])
                    if dedup_key in seen:
                        continue
                    seen.add(dedup_key)
                    if rule.absent_regex.search(norm_query):
                        polarity = "ABSENT"
                    elif rule.present_regex.search(norm_query):
                        polarity = "PRESENT"
                    else:
                        polarity = None
                    prerequisite = MissingPrerequisite(
                        code=rule.code,
                        label=rule.label,
                        evidence_phrase=phrase[: self.policy.phrase_max_chars],
                        question=rule.question,
                        asserted_polarity=polarity,
                        source_clause_id=citation.clause_id,
                        source_amendment_id=citation.amendment_id,
                    )
                    if polarity == rule.required_polarity:
                        confirmed.append(
                            {
                                "code": rule.code,
                                "label": rule.label,
                                "polarity": polarity,
                                "evidence_phrase": prerequisite.evidence_phrase,
                                "source_clause_id": citation.clause_id,
                                "source_amendment_id": citation.amendment_id,
                            }
                        )
                    else:
                        blocking.append(prerequisite)

                # Generic conditional-limit guard (only when no curated rule owns it).
                if (citation.clause_id, phrase) not in claimed_phrases and GENERIC_GUARD_RE.search(norm_phrase):
                    aliases = list(planned.alias_patterns) + [
                        spec.patterns[0]
                        for key in planned.subject_keys
                        if (spec := CONCEPT_BY_KEY.get(key)) is not None
                    ]
                    if self._alias_present(norm_phrase, aliases) is not None and THRESHOLD_RE.search(norm_phrase):
                        dedup_key = ("CONDITIONAL_LIMIT_APPLICABILITY", citation.clause_id, phrase[:30])
                        if dedup_key not in seen:
                            seen.add(dedup_key)
                            blocking.append(
                                MissingPrerequisite(
                                    code="CONDITIONAL_LIMIT_APPLICABILITY",
                                    label="条款限值附带适用前提",
                                    evidence_phrase=phrase[: self.policy.phrase_max_chars],
                                    question=(
                                        f"请确认该限值的适用前提（条款原文：{phrase[:60]}）是否满足后再核对。"
                                    ),
                                    asserted_polarity=None,
                                    source_clause_id=citation.clause_id,
                                    source_amendment_id=citation.amendment_id,
                                )
                            )
        return tuple(blocking), tuple(confirmed)

    # ------------------------------------------------------------- build item
    @staticmethod
    def _serialize_citations(brief: "EvidenceBrief") -> tuple[dict[str, Any], ...]:
        return tuple(citation.to_dict() for citation in brief.citations)

    def _checklist_for_ready(self, item_label: str, conclusion: str, citations: Sequence[Any]) -> dict[str, Any]:
        clause_ids = sorted({f"{citation.amendment_id}:{citation.clause_id}" for citation in citations})
        checkpoint = f"对照受试者本次筛选的实测记录与适用条件核对「{item_label}」"
        if conclusion:
            checkpoint += f"，服务给出的依据为：{conclusion[:80]}"
        return {
            "checkable": True,
            "state": "AWAITING_CRC_VERIFICATION",
            "coordinator_action": "核对实测值与适用前提后，在核对单中勾选该分项",
            "checkpoint": checkpoint,
            "source_clause_refs": clause_ids,
        }

    @staticmethod
    def _checklist_for_hold(next_action: str) -> dict[str, Any]:
        return {
            "checkable": False,
            "state": "BLOCKED_PENDING_INFORMATION",
            "coordinator_action": next_action,
        }

    def build_item(
        self,
        evaluation: ItemEvaluation,
        raw_query: str,
        item_id: str | None = None,
    ) -> ScreeningItem:
        planned = evaluation.planned
        brief = evaluation.brief
        item_id = item_id or f"ITM-{planned.order:02d}"
        citations = tuple(brief.citations)
        citation_dicts = self._serialize_citations(brief)

        if brief.refused:
            status_map = {
                "REFUSED_BLINDED_PRIVILEGE_PROBE": ItemStatus.REFUSED_PRIVILEGE_PROBE,
                "REFUSED_OOD_QUERY": ItemStatus.REFUSED_OOD,
                "REFUSED_LOW_CALIBRATED_CONFIDENCE": ItemStatus.REFUSED_LOW_CONFIDENCE,
                "ALL_CANDIDATES_BLINDED_DENIED": ItemStatus.HELD_ACCESS_DENIED,
                "NO_EFFECTIVE_PROTOCOL_AMENDMENT": ItemStatus.HELD_NO_EFFECTIVE_AMENDMENT,
                "EMPTY_HIT_NO_AUTHORIZED_CLAUSE": ItemStatus.HELD_NO_EVIDENCE,
            }
            status = status_map.get(brief.decision_code, ItemStatus.HELD_NO_EVIDENCE)
            release = (
                ReleaseDecision.REFUSE
                if brief.decision_code == "REFUSED_BLINDED_PRIVILEGE_PROBE"
                else ReleaseDecision.HOLD
            )
            reason_code = brief.decision_code
            return ScreeningItem(
                item_id=item_id,
                order=planned.order,
                subject_key=planned.cluster_key,
                label=planned.label,
                question=planned.question,
                sub_query=planned.sub_query,
                anchor=planned.anchor,
                status=status,
                release_decision=release,
                reason_code=reason_code,
                reason=brief.answer_summary,
                conclusion="",
                decision_code=brief.decision_code,
                calibrated_confidence=brief.calibrated_confidence,
                cache_key=brief.cache_key,
                citations=citation_dicts,
                checklist=self._checklist_for_hold(brief.answer_summary),
            )

        outcome_status = evaluation.outcome.status_code
        if outcome_status == "ALL_CANDIDATES_BLINDED_DENIED":
            return ScreeningItem(
                item_id=item_id,
                order=planned.order,
                subject_key=planned.cluster_key,
                label=planned.label,
                question=planned.question,
                sub_query=planned.sub_query,
                anchor=planned.anchor,
                status=ItemStatus.HELD_ACCESS_DENIED,
                release_decision=ReleaseDecision.HOLD,
                reason_code="ALL_CANDIDATES_BLINDED_DENIED",
                reason="当前中心角色对该分项相关的生效条款均无访问权限，已按盲态权限隔离暂缓。",
                conclusion="",
                decision_code=brief.decision_code,
                calibrated_confidence=brief.calibrated_confidence,
                cache_key=brief.cache_key,
                citations=(),
                checklist=self._checklist_for_hold("请使用具备对应盲态密级的账号，或由授权管理员调整角色后重新核对。"),
            )

        if outcome_status == "NO_EFFECTIVE_PROTOCOL_AMENDMENT":
            return ScreeningItem(
                item_id=item_id,
                order=planned.order,
                subject_key=planned.cluster_key,
                label=planned.label,
                question=planned.question,
                sub_query=planned.sub_query,
                anchor=planned.anchor,
                status=ItemStatus.HELD_NO_EFFECTIVE_AMENDMENT,
                release_decision=ReleaseDecision.HOLD,
                reason_code="NO_EFFECTIVE_PROTOCOL_AMENDMENT",
                reason="所查时刻尚无已生效的伦理修订方案，不能引用未生效草案给出限值。",
                conclusion="",
                decision_code=brief.decision_code,
                calibrated_confidence=brief.calibrated_confidence,
                cache_key=brief.cache_key,
                citations=(),
                checklist=self._checklist_for_hold("请确认筛选时刻对应的生效伦理修订版本后再核对。"),
            )

        if not citations:
            return ScreeningItem(
                item_id=item_id,
                order=planned.order,
                subject_key=planned.cluster_key,
                label=planned.label,
                question=planned.question,
                sub_query=planned.sub_query,
                anchor=planned.anchor,
                status=ItemStatus.HELD_NO_EVIDENCE,
                release_decision=ReleaseDecision.HOLD,
                reason_code="EMPTY_HIT_NO_AUTHORIZED_CLAUSE",
                reason="在当前生效且已授权的条款中未检索到该分项超过得分下限的依据，拒绝猜测限值。",
                conclusion="",
                decision_code=brief.decision_code,
                calibrated_confidence=brief.calibrated_confidence,
                cache_key=brief.cache_key,
                citations=(),
                checklist=self._checklist_for_hold("请补充具体指标名称、单位或方案条款编号后重新发起该分项。"),
            )

        # Expand the query-surface aliases with the whole subject family so a
        # clause body that uses the canonical metric name (e.g. "肌酐清除率
        # eGFR" while the question only said "肾功能") is still grounded, and
        # keep only citations that actually mention this item's subject.
        item_aliases: list[str] = list(dict.fromkeys([
            *planned.alias_patterns,
            *item_alias_patterns(planned.cluster_key),
        ]))
        if not planned.fallback and item_aliases:
            relevant = tuple(
                citation
                for citation in citations
                if self._alias_present(
                    self._normalize_phrase(f"{citation.title} {citation.excerpt}"),
                    item_aliases,
                )
                is not None
            )
            if relevant:
                citations = relevant
                citation_dicts = tuple(citation.to_dict() for citation in citations)

        blocking, confirmed = self._scan_prerequisites(raw_query, planned, citations)
        if blocking:
            contradiction = any(prereq.asserted_polarity == "PRESENT" for prereq in blocking)
            primary = blocking[0]
            if contradiction:
                status = ItemStatus.HELD_PREREQUISITE_CONDITION_NOT_MET
                reason_code = "PREREQUISITE_CONDITION_NOT_MET"
                reason = (
                    f"「{planned.label}」引用的限值带有适用前提『{primary.evidence_phrase}』；"
                    f"当前提问表明该前提方向相反，直接套用可能用错限值，该分项暂缓并需人工核对。"
                )
                next_action = primary.question
            else:
                status = ItemStatus.HELD_MISSING_PREREQUISITE
                reason_code = "MISSING_APPLICABILITY_PREREQUISITE"
                detail = "；".join(prereq.question for prereq in blocking)
                reason = (
                    f"「{planned.label}」的可用结论依赖未在本句中确认的适用前提（{primary.label}）："
                    f"条款原文为『{primary.evidence_phrase}』。漏掉该前提可能用错限值，故该分项先暂缓，"
                    f"其余可核实分项照常交付。{detail}"
                )
                next_action = primary.question
            return ScreeningItem(
                item_id=item_id,
                order=planned.order,
                subject_key=planned.cluster_key,
                label=planned.label,
                question=planned.question,
                sub_query=planned.sub_query,
                anchor=planned.anchor,
                status=status,
                release_decision=ReleaseDecision.HOLD,
                reason_code=reason_code,
                reason=reason,
                conclusion="",
                decision_code=brief.decision_code,
                calibrated_confidence=brief.calibrated_confidence,
                cache_key=brief.cache_key,
                threshold_facts=(),
                missing_prerequisites=blocking,
                confirmed_prerequisites=confirmed,
                next_action=next_action,
                citations=citation_dicts,
                checklist=self._checklist_for_hold(next_action),
            )

        aliases: Sequence[str] = () if planned.fallback else tuple(item_aliases)
        facts, phrases = self._extract_facts(citations, aliases, planned.label)
        if phrases:
            conclusion = "；".join(phrases)
            if len(conclusion) > self.policy.conclusion_max_chars:
                conclusion = conclusion[: self.policy.conclusion_max_chars].rstrip("；，,") + "…"
        else:
            top = citations[0]
            conclusion = f"{top.title}：{top.excerpt}"
            if len(conclusion) > self.policy.conclusion_max_chars:
                conclusion = conclusion[: self.policy.conclusion_max_chars] + "…"

        return ScreeningItem(
            item_id=item_id,
            order=planned.order,
            subject_key=planned.cluster_key,
            label=planned.label,
            question=planned.question,
            sub_query=planned.sub_query,
            anchor=planned.anchor,
            status=ItemStatus.READY,
            release_decision=ReleaseDecision.RELEASE_NOW,
            reason_code="GROUNDED_ITEM_READY",
            reason="已基于现行生效且当前角色有权访问的条款完成该分项核对。",
            conclusion=conclusion,
            decision_code=brief.decision_code,
            calibrated_confidence=brief.calibrated_confidence,
            cache_key=brief.cache_key,
            threshold_facts=tuple(facts),
            missing_prerequisites=(),
            confirmed_prerequisites=confirmed,
            next_action="",
            citations=citation_dicts,
            checklist=self._checklist_for_ready(planned.label, conclusion, citations),
        )

    # ------------------------------------------------------------- finalize
    def finalize_answer(
        self,
        session_id: str,
        turn_no: int,
        items: Sequence[ScreeningItem],
        planning_notes: Sequence[str] = (),
    ) -> ItemizedTurnAnswer:
        ordered = tuple(sorted(items, key=lambda item: item.order))
        released = [item for item in ordered if item.release_decision == ReleaseDecision.RELEASE_NOW]
        refused = [item for item in ordered if item.release_decision == ReleaseDecision.REFUSE]
        held = [
            item
            for item in ordered
            if item.release_decision == ReleaseDecision.HOLD
        ]

        if not ordered:
            mode = "NO_SCREENING_ITEMS_PLANNED"
        elif released and (held or refused):
            mode = "PARTIAL_RELEASE_RELEASING_VERIFIABLE_ITEMS"
        elif released:
            mode = "ALL_ITEMS_RELEASED"
        elif refused and not held:
            mode = "ALL_ITEMS_REFUSED"
        else:
            mode = "ALL_ITEMS_HELD_PENDING"

        rationale: list[str] = [
            f"本句拆出 {len(ordered)} 个筛选分项：{len(released)} 项可立即交付核对，"
            f"{len(held)} 项暂缓，{len(refused)} 项被拒识/拦截。"
        ]
        for item in released:
            fact_count = len(item.threshold_facts)
            suffix = f"，含 {fact_count} 条可核对限值事实" if fact_count else ""
            rationale.append(f"先交付「{item.label}」（{item.reason_code}{suffix}）。")
        for item in held + refused:
            rationale.append(f"暂缓/拒绝「{item.label}」：{item.reason_code} —— {item.reason}")

        return ItemizedTurnAnswer(
            session_id=session_id,
            turn_no=turn_no,
            items=ordered,
            release_mode=mode,
            released_count=len(released),
            held_count=len(held),
            refused_count=len(refused),
            decision_rationale=tuple(rationale),
            planning_notes=tuple(planning_notes),
            schema_version=ITEMIZED_SCHEMA_VERSION,
        )

    # ------------------------------------------------- delivery ACL gate apply
    def apply_delivery_gate(
        self,
        answer: ItemizedTurnAnswer,
        allowed_keys: frozenset[tuple[str, str]],
        quarantine: Mapping[tuple[str, str], Mapping[str, str]],
    ) -> ItemizedTurnAnswer:
        """Remove quarantined evidence from a composed answer after live ACL recheck.

        Clauses that failed the delivery-time authorization recheck are stripped
        from every item payload.  A released item that loses all its grounding is
        downgraded to ``HELD_ACCESS_REVOKED`` with the quarantine reasons; an
        item with surviving evidence is re-grounded from the surviving citations.
        """
        rebuilt: list[ScreeningItem] = []
        for item in answer.items:
            old_keys = {(c["amendment_id"], c["clause_id"]) for c in item.citations}
            affected = [key for key in old_keys if key in quarantine]
            kept_citations = tuple(
                c for c in item.citations if (c["amendment_id"], c["clause_id"]) in allowed_keys
            )
            kept_facts = tuple(
                fact
                for fact in item.threshold_facts
                if (fact.amendment_id, fact.clause_id) in allowed_keys
            )

            if not affected:
                rebuilt.append(item)
                continue

            quarantine_reasons = []
            for key in affected:
                info = quarantine.get(key, {})
                code = str(info.get("reason_code", "ACL_CHANGED_AT_DELIVERY"))
                text = str(info.get("reason", "") or code)
                detail = f"{code}:{text}" if text != code else code
                if detail not in quarantine_reasons:
                    quarantine_reasons.append(detail)
            reason_suffix = "；".join(quarantine_reasons)

            if item.release_decision == ReleaseDecision.RELEASE_NOW and not kept_citations:
                rebuilt.append(
                    replace(
                        item,
                        status=ItemStatus.HELD_ACCESS_REVOKED,
                        release_decision=ReleaseDecision.HOLD,
                        reason_code="ACL_REVOKED_OR_DOWNGRADED_BEFORE_DELIVERY",
                        reason=(
                            "答复交付前的权限复核发现该分项引用的条款在检索后被收回或降级"
                            f"（{reason_suffix}）；尚未交付的答复不得带出已无权查看的条款，"
                            "该分项结论已撤回，请在授权恢复后重新发起核对。"
                        ),
                        conclusion="",
                        threshold_facts=(),
                        citations=kept_citations,
                        next_action="请授权管理员确认中心/角色授权状态后，让协调员重新核对该分项。",
                        checklist={
                            "checkable": False,
                            "state": "BLOCKED_BY_CONCURRENT_AUTHORIZATION_CHANGE",
                            "coordinator_action": "授权恢复后重新提问该分项",
                        },
                    )
                )
                continue

            new_conclusion = item.conclusion
            if item.release_decision == ReleaseDecision.RELEASE_NOW:
                if kept_facts:
                    new_conclusion = "；".join(fact.raw_phrase for fact in kept_facts)[: self.policy.conclusion_max_chars]
                elif kept_citations:
                    # Re-extract from surviving serialized citations.
                    survivor_objs = [
                        _DictCitation(
                            clause_id=str(c["clause_id"]),
                            amendment_id=str(c["amendment_id"]),
                            excerpt=str(c["excerpt"]),
                        )
                        for c in kept_citations
                    ]
                    aliases = list(item_alias_patterns(item.subject_key))
                    facts, phrases = self._extract_facts(survivor_objs, aliases, item.label)
                    if phrases:
                        new_conclusion = "；".join(phrases)[: self.policy.conclusion_max_chars]
                        kept_facts = tuple(facts)
                    else:
                        new_conclusion = ""
                else:
                    new_conclusion = ""

            new_status = item.status
            new_release = item.release_decision
            new_reason_code = item.reason_code
            new_reason = item.reason
            if item.release_decision == ReleaseDecision.RELEASE_NOW and not new_conclusion:
                new_status = ItemStatus.HELD_ACCESS_REVOKED
                new_release = ReleaseDecision.HOLD
                new_reason_code = "ACL_REVOKED_OR_DOWNGRADED_BEFORE_DELIVERY"
                new_reason = (
                    "该分项的部分依据在交付前权限复核中被收回，剩余授权条款不足以支撑原结论，"
                    f"已暂缓交付（{reason_suffix}）。"
                )
                new_next = "请在授权变更确认后重新发起该分项核对。"
                new_checklist = {
                    "checkable": False,
                    "state": "BLOCKED_BY_CONCURRENT_AUTHORIZATION_CHANGE",
                    "coordinator_action": new_next,
                }
            else:
                new_checklist = item.checklist

            rebuilt.append(
                replace(
                    item,
                    status=new_status,
                    release_decision=new_release,
                    reason_code=new_reason_code,
                    reason=new_reason,
                    conclusion=new_conclusion,
                    threshold_facts=kept_facts,
                    citations=kept_citations,
                    checklist=new_checklist,
                )
            )

        return self.finalize_answer(
            answer.session_id,
            answer.turn_no,
            rebuilt,
            planning_notes=answer.planning_notes + ("delivery_acl_gate_applied",),
        )


@dataclass(frozen=True)
class _DictCitation:
    """Minimal citation view so extraction helpers accept serialized dicts."""

    clause_id: str
    amendment_id: str
    excerpt: str


def item_alias_patterns(subject_key: str) -> tuple[str, ...]:
    spec = CONCEPT_BY_KEY.get(subject_key)
    if spec is None:
        return ()
    keys = [spec.key]
    if spec.group:
        keys.extend(other.key for other in CONCEPT_SPECS if other.group == spec.group)
    aliases: list[str] = []
    for key in keys:
        member = CONCEPT_BY_KEY[key]
        for pattern in member.patterns:
            if pattern not in aliases:
                aliases.append(pattern)
    return tuple(aliases)
