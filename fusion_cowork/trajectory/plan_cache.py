import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# exp/plan-cache: AWM-style plan library (arXiv 2409.07429 online mode analog).
# fusion-horizon v15 evidence (factory-research/experiments/long-horizon,
# results_v15.json): a deterministic tool-inventory signature retrieves a
# previously compiled plan with zero LLM tokens on the warm path — the v15
# warm epoch served all 20 structures at 0 align tokens with strict success
# unchanged (the v9 baseline pays ~1.5k align tokens per structure every
# time). Retrieval is mechanical (rule 5): no LLM decides the cache hit, a
# multiset of node names does. Reuse is gated by a coverage integrity check —
# a cached plan whose nodes no longer cover the incoming evidence falls
# through to full compilation instead of corrupting the run (v11 lesson:
# a plan keyed on tools that are not in the target vocabulary fails silently
# unless validated as a separate check).

_CACHE_ENV = "FUSION_COWORK_PLAN_CACHE"


def plan_cache_enabled() -> bool:
    # opt-in, default OFF: absent env keeps every compile on the LLM path
    return str(os.environ.get(_CACHE_ENV, "")).strip().lower() in ("1", "true", "on", "yes")


def plan_signature(steps: List[Any]) -> Tuple[str, ...]:
    # deterministic signature: sorted multiset of node names in the evidence.
    # Node names are the task's actual vocabulary (v15: tool-inventory
    # signature); order and fault placement stay out of the key so held-out
    # family members hit while foreign structures miss.
    names = []
    for s in steps or []:
        if isinstance(s, dict):
            name = str(s.get("node_name", "") or "")
        else:
            name = str(getattr(s, "node_name", "") or "")
        if name:
            names.append(name)
    return tuple(sorted(names))


def plan_covers(plan: Dict[str, Any], signature: Tuple[str, ...]) -> bool:
    # integrity gate: every node the plan executes must exist in the incoming
    # evidence vocabulary. A plan referencing unknown nodes would fail at
    # create_node time (or worse, run a stale node); reject instead.
    evidence = set(signature)
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not steps:
        return False
    for step in steps:
        if not isinstance(step, dict):
            return False
        if str(step.get("node", "") or "") not in evidence:
            return False
    return True


class PlanLibrary:
    # in-memory plan library; keyed by plan_signature. One instance per
    # serving process; callers own the lifetime (module-level default below).
    def __init__(self) -> None:
        self._plans: Dict[Tuple[str, ...], Dict[str, Any]] = {}
        self.hits = 0
        self.misses = 0
        # issue #727 (ExpGuard): provenance + quarantine — what enters the pool is
        # gated before it can corrupt downstream replays
        self._provenance: Dict[Tuple[str, ...], PlanProvenance] = {}
        self._quarantine: Dict[Tuple[str, ...], Dict[str, Any]] = {}
        self.refusals = 0

    def lookup(self, signature: Tuple[str, ...]) -> Optional[Dict[str, Any]]:
        # quarantined entries are excluded from retrieval by construction (never stored here)
        return self._plans.get(signature)

    def store(self, signature: Tuple[str, ...], plan: Dict[str, Any]) -> None:
        steps = plan.get("steps") if isinstance(plan, dict) else None
        if not isinstance(steps, list) or not steps:
            logger.warning("plan_cache: refusing to store empty plan for signature of %s nodes", len(signature))
            return
        self._plans[signature] = plan
        logger.info("plan_cache: stored plan (%s steps) for signature of %s nodes", len(steps), len(signature))

    def admit(
        self,
        signature: Tuple[str, ...],
        plan: Dict[str, Any],
        *,
        steps: List[Any],
        run_id: str = "",
        terminal_class: str = "",
        fault_flags: Optional[List[Any]] = None,
    ) -> Tuple[bool, "PlanProvenance"]:
        """issue #727 (ExpGuard): admission gate on the distillation pool.

        A candidate is admitted only when its source trajectory is
        terminal_class=delivered_ok, carries no unresolved fault flags, and every
        distilled step is backed by at least one recorded output. Refused
        candidates go to quarantine (excluded from replay, auditable) with the
        fault flags in the refusal record; the plan itself still returns to the
        caller — only pool entry is gated.
        """
        unresolved = _unresolved_faults(fault_flags or [])
        backing = _evidence_backing(steps)
        unbacked = [
            str(s.get("node", "") or "")
            for s in (plan.get("steps") or [])
            if isinstance(s, dict) and backing.get(str(s.get("node", "") or ""), 0) < 1
        ]
        admitted = True
        reasons: List[str] = []
        if terminal_class != "delivered_ok":
            admitted = False
            reasons.append(f"terminal_class={terminal_class or 'unknown'} (delivered_ok required)")
        if unresolved:
            admitted = False
            reasons.append(f"unresolved fault flags: {unresolved}")
        if unbacked:
            admitted = False
            reasons.append(f"steps without recorded output evidence: {unbacked}")
        record = PlanProvenance(
            run_id=run_id,
            terminal_class=terminal_class,
            fault_flags=[str(f) for f in (fault_flags or [])],
            evidence_backing=backing,
            admitted=admitted,
            reason="; ".join(reasons) if reasons else "ok",
        )
        if not admitted:
            self.refusals += 1
            self._quarantine[signature] = {"plan": plan, "record": record}
            logger.warning(
                "plan_cache: admission refused for signature of %s nodes (quarantined, refusals=%s): %s",
                len(signature),
                self.refusals,
                record.reason,
            )
            return False, record
        self.store(signature, plan)
        self._provenance[signature] = record
        logger.info(
            "plan_cache: admitted plan for signature of %s nodes (run_id=%s, terminal_class=%s, evidence=%s nodes backed)",
            len(signature),
            run_id or "-",
            terminal_class,
            len(backing),
        )
        return True, record

    def provenance(self, signature: Tuple[str, ...]) -> Optional["PlanProvenance"]:
        return self._provenance.get(signature)

    def quarantined(self) -> Dict[Tuple[str, ...], Dict[str, Any]]:
        # audit surface: refused entries with their refusal records, excluded from replay
        return dict(self._quarantine)

    def size(self) -> int:
        return len(self._plans)


_default_library = PlanLibrary()


@dataclass
class PlanProvenance:
    # issue #727 (ExpGuard): provenance carried by every admitted pool entry —
    # source run, terminal class, fault flags, per-node output-evidence counts
    run_id: str = ""
    terminal_class: str = ""
    fault_flags: List[str] = field(default_factory=list)
    evidence_backing: Dict[str, int] = field(default_factory=dict)
    admitted: bool = False
    reason: str = ""


def _unresolved_faults(fault_flags: List[Any]) -> List[str]:
    # a flag is unresolved unless it is explicitly {"resolved": true}; plain
    # strings count as unresolved (silent faults are the corrupt-source case)
    out: List[str] = []
    for f in fault_flags:
        if isinstance(f, dict):
            if not f.get("resolved"):
                out.append(str(f.get("fault") or f))
        elif f:
            out.append(str(f))
    return out


def _evidence_backing(steps: List[Any]) -> Dict[str, int]:
    # per-node count of recorded outputs — every distilled condition must be
    # backed by at least one (reuse without evidence reintroduces drift)
    backing: Dict[str, int] = {}
    for s in steps or []:
        if isinstance(s, dict):
            name = str(s.get("node_name", "") or "")
            output = s.get("output_data", "__missing__")
        else:
            name = str(getattr(s, "node_name", "") or "")
            output = getattr(s, "output_data", "__missing__")
        if not name:
            continue
        if output is not None and output != "__missing__" and output != {}:
            backing[name] = backing.get(name, 0) + 1
    return backing


def get_plan_library() -> PlanLibrary:
    return _default_library


async def cached_compile(
    steps: List[Any],
    signature: Tuple[str, ...],
    extract: Any,
    store_ok: bool = True,
    run_id: str = "",
    terminal_class: str = "",
    fault_flags: Optional[List[Any]] = None,
) -> Tuple[Dict[str, Any], bool]:
    # retrieval wrapper around full compilation. extract() is the async
    # zero-arg callable that pays the LLM call; on a valid hit it never runs.
    # store_ok=False (compile source run failed) means the fresh plan is
    # returned but NOT stored — a plan distilled from a failed run would
    # poison every future hit for that signature. Returns (plan, from_cache).
    # issue #727 (ExpGuard): pool entry additionally passes the admission gate —
    # terminal_class must be delivered_ok, no unresolved fault flags, every
    # distilled step backed by recorded output evidence; refusals quarantine.
    lib = get_plan_library()
    if plan_cache_enabled():
        hit = lib.lookup(signature)
        if hit is not None and plan_covers(hit, signature):
            lib.hits += 1
            logger.info(
                "plan_cache: HIT for signature of %s nodes (hits=%s misses=%s)", len(signature), lib.hits, lib.misses
            )
            return hit, True
        lib.misses += 1
        logger.info(
            "plan_cache: MISS for signature of %s nodes (hits=%s misses=%s)", len(signature), lib.hits, lib.misses
        )
    plan = await extract()
    if plan_cache_enabled() and store_ok and plan.get("steps"):
        tc = terminal_class or ("delivered_ok" if store_ok else "task_failed")
        lib.admit(signature, plan, steps=steps, run_id=run_id, terminal_class=tc, fault_flags=fault_flags)
    return plan, False
