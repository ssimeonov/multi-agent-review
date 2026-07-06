# Convergence Evidence — When to Stop Iterating

Reference material for the `/multi-review` skill agent. Use this when deciding whether to launch another wave.

---

## Debugging Decay (DDI Research)

**Source:** Awan, Adnan & Kuhn (2025), "Measuring and mitigating debugging effectiveness decay in code language models," *Scientific Reports.*

LLM debugging effectiveness follows exponential decay within a fixed context:

```
E(t) = E₀ · e^(-λ·t)
```

Empirical findings across models:

| Model | Effectiveness exhausted by |
|-------|---------------------------|
| GPT-4 | Wave 3 |
| GPT-3.5 | Wave 4 |
| Qwen2.5-coder | Wave 5 |

- 60–80% of debugging capability is lost within 2–3 iterations across all models
- **Strategic fresh start outperforms continued iteration**: resetting context at the calculated intervention point consistently beats grinding in the same conversation

Key implication: fresh reviewer with fresh context can match the effectiveness of a first pass. Do not continue in the same conversation — each wave must be a new agent.

---

## Review Quality vs. Scope

**Source:** SmartBear/Cisco study (2,500 reviews, 3.2M LOC)

| LOC reviewed | Detection rate |
|-------------|----------------|
| 200–400 | up to 90% |
| 1,000+ | ~70% |

- Reviewer fatigue sets in after approximately 60 minutes
- Best detection speed: under 300 LOC/hour
- Optimal review unit: 200–400 LOC

**Source:** Sadowski & Soderberg (2018), Google ICSE-SEIP: smaller, focused changes receive more thorough analysis than large diffs.

Design implication: wave N narrows scope to files changed by wave N-1 plus unfixed items. Do not re-review the full changeset.

---

## Adversarial Diversity (When to Use Multiple Reviewers)

**Source:** ICLR 2025 (20,000 reviews): single LLM is insufficient for maximum coverage; a two-actor pipeline optimized for feedback diversity outperformed single-pass approaches.

**Source:** Cursor BugBot: 8 parallel review passes with randomized diff order.

The decision about single vs multiple reviewers is about **impact and maturity**, not LOC thresholds:
- **Dual/panel justified**: shared framework/library code (many downstream consumers), fresh implementation (no prior review cycles), security-sensitive paths, code that's hard to test (concurrency, distributed systems)
- **Single sufficient**: application-level code with narrow blast radius, experiment/prototype code, code that already went through review cycles, well-tested code with good coverage
- **Lighter review**: experimental/throwaway code, config changes, documentation

The skill should assess impact (how many things depend on this code?) and maturity (has this been reviewed before?) rather than counting LOC.

**Project experience (Wave 1):** Wave 1 reviewed frameworks that had already been through multiple review cycles — the low finding count (15 findings, 0 P0/P1) reflects maturity, not single-reviewer sufficiency on fresh code.

---

## Fix Reliability

**Source:** GitHub Copilot Autofix: fixes are tested internally but always surfaced as suggestions. "You must always consider the limitations of AI."

**Source:** ScienceDirect systematic review of 49 studies (2025): "refactored code by LLMs is not reliable for unsupervised application."

Implication: fixes proposed by wave N must be verified by wave N+1. Never auto-apply without review. Fix success rate dropping is a convergence signal.

---

## Context Isolation

**Source:** Schmid (2025), "Agents 2.0": delegation requires strict context isolation between parent and sub-agents. Fresh context per subtask prevents cross-interference and reasoning drift.

Each wave is a complete `kickoff` invocation. Wave N's prompt seeds with:
- Findings from wave N-1
- Verification of which fixes were applied
- Regression watch for items fixed in previous waves
- Unfixed items carried forward

---

## Convergence Decision Rules

| Condition | Action | Evidence basis |
|-----------|--------|----------------|
| No P0/P1 remaining and user did not request deeper fixes | Stop | Mission accomplished |
| No new findings at target severity (default P0/P1; user-defined otherwise) | Stop | Nothing left to find |
| Fix success rate declining | Stop | DDI intervention point |
| Marginal improvement below threshold | Stop | Diminishing returns |
| Hard cap: wave 3 reached | Stop | DDI: effectiveness exhausted |

The hard cap is wave 3. Past that point, the model is effectively noise-generating, not finding new issues.

Stop criteria respect user intent. No P0/P1 remaining triggers a stop by default. If the user explicitly requested deeper fixes (e.g., "fix everything including P2/P3"), the goal shifts — iterate until that goal is met or the hard cap is reached. "No new findings at target severity" uses the severity level implied by the user's request, not a hardcoded P0/P1 threshold.

---

## Full Citations

- Awan, Adnan & Kuhn (2025). "Measuring and mitigating debugging effectiveness decay in code language models." *Scientific Reports.* https://www.nature.com/articles/s41598-025-27846-5

- Rasheed et al. (2024). Systematic review: LLM-assisted code review. arXiv:2404.18496v2. https://arxiv.org/html/2404.18496v2

- Anonymous (2025). Multi-actor LLM review pipeline. ICLR 2025. arXiv:2504.09737. https://arxiv.org/abs/2504.09737

- Systematic review of LLM refactoring reliability (49 studies, 2025). *ScienceDirect.* https://www.sciencedirect.com

- Sadowski, C. & Soderberg, E. (2018). "Modern code review: a case study at Google." ICSE-SEIP 2018. https://sback.it/publications/icse2018seip.pdf

- CrashOverride (2025). "Prompting LLM security reviews." https://crashoverride.com/blog/prompting-llm-security-reviews

- Schmid, P. (2025). "Agents 2.0 — Deep Agents." https://philschmid.de/agents-2.0-deep-agents
