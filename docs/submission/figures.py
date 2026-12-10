"""Figures for the CareLoop submission document. Colours follow CareLoop's tokens: purple = Foundry agents,
grey = plain code, aubergine = people, marigold = Tomi, red only for red flags and escalations."""
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch

OUT = Path(__file__).parent / "figures"
OUT.mkdir(exist_ok=True)
INK, MUTED, LINE = "#111111", "#444444", "#1F3A4D"
STYLE = {  # muted: black text, pale fills, dark slate lines; red only for the red-flag path
    "agent": dict(fc="#EEF3F1", ec="#4E7A72", tc=INK),
    "tomi": dict(fc="#EEF3F1", ec="#4E7A72", tc=INK),
    "code": dict(fc="#F5F5F5", ec="#6B6B6B", tc=INK),
    "human": dict(fc="#F6EFE4", ec="#B98B4E", tc=INK),
    "red": dict(fc="#FFFFFF", ec="#B42318", tc=INK),
    "data": dict(fc="#FFFFFF", ec="#8A8A8A", tc=INK),
    "azure": dict(fc="#EEF3F8", ec=LINE, tc=INK),
}
plt.rcParams.update({"font.family": "Arial", "font.size": 9})


def canvas(w, h):
    fig, ax = plt.subplots(figsize=(w, h), dpi=200)
    ax.set_xlim(0, w * 10)
    ax.set_ylim(0, h * 10)
    ax.axis("off")
    return fig, ax


def box(ax, x, y, w, h, text, kind="code", size=8.5, bold_first=True):
    s = STYLE[kind]
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.02,rounding_size=1.2", fc=s["fc"], ec=s["ec"], lw=1.3))
    lines = text.split("\n")
    total = len(lines)
    for i, line in enumerate(lines):
        ax.text(x + w / 2, y + h / 2 + (total / 2 - i - 0.5) * size * 0.19, line, ha="center", va="center", color=s["tc"],
                fontsize=size if i else size + 0.3, fontweight="bold" if (i == 0 and bold_first) else "normal")
    return (x, y, w, h)


def arrow(ax, a, b, text="", kind="normal", rad=0.0, side="right", fontsize=7.2, connection=None):
    color = {"normal": LINE, "red": "#B42318", "human": LINE}[kind]
    ax.add_patch(FancyArrowPatch(a, b, arrowstyle="-|>", mutation_scale=11, lw=1.2, color=color,
                                 connectionstyle=connection or f"arc3,rad={rad}", shrinkA=2, shrinkB=2))
    if text:
        mx, my = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
        if side == "above":
            ax.text(mx, my + 1.3, text, ha="center", va="bottom", fontsize=fontsize, color=color, style="italic")
        else:
            ax.text(mx + (1.2 if side == "right" else -1.2), my, text, ha="left" if side == "right" else "right", va="center",
                    fontsize=fontsize, color=color, style="italic")


def legend(ax, x, y, items):
    for i, (kind, label) in enumerate(items):
        s = STYLE[kind]
        ax.add_patch(FancyBboxPatch((x + i * 17, y), 3, 2.2, boxstyle="round,pad=0.02,rounding_size=0.5", fc=s["fc"], ec=s["ec"], lw=1))
        ax.text(x + i * 17 + 4, y + 1.1, label, va="center", fontsize=7.5, color=INK)


def save(fig, name):
    fig.savefig(OUT / name, bbox_inches="tight", pad_inches=0.08, facecolor="white")
    plt.close(fig)


# ---------- Figure 1: architecture
fig, ax = canvas(10, 7.9)
W = 100
box(ax, 2, 64, 46, 8, "Patients and family helpers\nPatient app (React, mobile-first): chat with Tomi", "human")
box(ax, 52, 64, 46, 8, "Clinicians and care-team staff\nDashboard (React): review plans, escalations", "human")
box(ax, 2, 34, 96, 26, "", "data")
ax.text(4, 57.6, "CareLoop backend (FastAPI): decides, checks and saves. Agents only propose.", fontsize=8.8, fontweight="bold", color=INK)
box(ax, 4, 46, 22, 9, "Red-flag rules\nred_flags.json, 8 rules,\n4 languages, before any agent", "red", size=7.6)
box(ax, 28, 46, 22, 9, "Plan rules + number check\ndoses, times, dates\nmust match the note", "code", size=7.6)
box(ax, 52, 46, 21, 9, "Reply guards\nno advice, no new numbers,\nmedical Q -> care team", "code", size=7.6)
box(ax, 75, 46, 21, 9, "Tools (run by our code)\nlook_up_medicine,\nask_care_team,\nask_to_move_visit", "code", size=7.2)
box(ax, 4, 36, 30, 8, "Orchestration (llm.py / foundry.py)\npinned agent versions, retries", "code", size=7.6)
box(ax, 36, 36, 30, 8, "Telemetry (OpenTelemetry)\none span per agent run, no patient text", "code", size=7.6)
box(ax, 68, 36, 28, 8, "Records (SQL)\nplans, tasks, events, escalations", "code", size=7.6)
box(ax, 2, 1, 58, 29, "", "azure")
ax.text(4, 27.4, "Microsoft Foundry: 8 prompt agents on gpt-oss-120b", fontsize=8.8, fontweight="bold", color=INK)
agents = ["Care Plan", "Plan Verifier", "Language", "Check-in", "Tomi Chat", "Escalation", "Clinician\nAssistant", "Clinician\nAnswers"]
for i, name in enumerate(agents):
    col, row = i % 4, i // 4
    box(ax, 4 + col * 13.8, 16.5 - row * 9.2, 12.4, 7.6, name, "tomi" if name == "Tomi Chat" else "agent", size=7.6)
ax.text(31, 3.2, "Prompt Shields (Azure AI Content Safety) screens every call", ha="center", fontsize=7.2, color=MUTED, style="italic")
box(ax, 67, 19, 31, 11, "Knowledge (read-only, via tools)\nMedlinePlus + FDA labels,\napproved plan, facility resources", "data", size=7.8)
box(ax, 67, 1, 31, 12, "Application Insights\n+ Log Analytics\ntraces, metrics, dashboards", "azure", size=7.8)
arrow(ax, (25, 64), (25, 60.2))
arrow(ax, (75, 64), (75, 60.2))
arrow(ax, (19, 33.6), (19, 30.2))
ax.text(20.3, 31.9, "Responses API (agent_reference)", va="center", fontsize=7, color=MUTED, style="italic")
arrow(ax, (63.5, 36), (67, 7), "", connection="angle,angleA=-90,angleB=180,rad=0")
ax.text(62.6, 32, "spans + metrics", ha="right", va="center", fontsize=6.8, color=MUTED, style="italic")
legend(ax, 2, 75.8, [("agent", "Foundry agent"), ("code", "Plain code"), ("red", "Red-flag path"), ("human", "People"), ("azure", "Azure service")])
save(fig, "fig1-architecture.png")


# ---------- Figure 2: plan flow
fig, ax = canvas(10, 4.2)
ax.set_ylim(0, 38)
steps = [
    ("Discharge note\nclinician\npastes it", "data"),
    ("Care Plan\nagent\nnote -> draft\nJSON, temp 0", "agent"),
    ("Grounding\n(code)\ndrops what is\nnot in the note", "code"),
    ("Plan Verifier\nagent + rules\nflag issues\nwith quotes", "agent"),
    ("Clinician\nreviews and\napproves\n(human)", "human"),
    ("Language\nagent\nHausa, Yoruba,\nIgbo", "agent"),
    ("Patient app\ntasks and\nreminders", "data"),
]
w, gap = 12.4, 1.85
for i, (text, kind) in enumerate(steps):
    x = 1 + i * (w + gap)
    box(ax, x, 20, w, 13, text, kind, size=7.0)
    if i:
        arrow(ax, (x - gap + 0.1, 26.5), (x - 0.1, 26.5))
labels = ["note text", "draft plan", "grounded plan", "plan + issues", "approved plan", "checked lines"]
for i, label in enumerate(labels):
    x = 1 + (i + 1) * (w + gap) - gap / 2
    ax.text(x, 35.2, label, ha="center", fontsize=6.8, color=MUTED, style="italic")
ax.text(1, 12.5, "Checks between steps:", fontsize=7.8, fontweight="bold", color=INK)
ax.text(1, 8.8, "- A plan with an open high-severity issue cannot be approved without an explicit override.", fontsize=7.6, color=INK)
ax.text(1, 5.6, "- A translated line is sent only if every number and protected name survives; otherwise the patient gets English.", fontsize=7.6, color=INK)
ax.text(1, 2.4, "- Every agent run is one span in one trace (careloop discharge_pipeline).", fontsize=7.6, color=INK)
save(fig, "fig2-plan-flow.png")


# ---------- Figure 3: patient message + escalation flow
fig, ax = canvas(10, 5.6)
ax.set_ylim(5, 60)
box(ax, 1, 46, 15, 9, "Patient message\n(app chat)", "data", size=7.8)
box(ax, 24, 46, 19, 9, "Red-flag rules (code)\n8 rules, 4 languages", "red", size=7.8)
box(ax, 50, 46, 21, 9, "Red flag: emergency line\n\"go to the nearest hospital\"\n+ escalation opened", "red", size=7.4)
box(ax, 76, 46, 23, 9, "Escalation agent\nfactual brief (quotes,\nno diagnosis) -> dashboard", "agent", size=7.4)
arrow(ax, (16, 50.5), (24, 50.5))
arrow(ax, (43, 50.5), (50, 50.5), "red flag", kind="red", side="above", fontsize=6.6)
arrow(ax, (71, 50.5), (76, 50.5))
box(ax, 24, 28, 19, 10, "Check-in agent\nproposes ONE tool:\nmark_task_done /\nreport_barrier", "agent", size=7.4)
arrow(ax, (33.5, 46), (33.5, 38.2), "no red flag", side="right", fontsize=6.6)
box(ax, 1, 28, 15, 10, "Patient confirms\n\"Is that right?\"\nyes -> task done", "human", size=7.4)
arrow(ax, (24, 33), (16.2, 33), "done?", side="above", fontsize=6.6)
box(ax, 50, 28, 21, 10, "Barrier step (code)\nonly facility-approved\noptions; 2 fails -> amber", "code", size=7.4)
arrow(ax, (43, 33), (50, 33), "barrier", side="above", fontsize=6.6)
box(ax, 24, 8, 19, 12, "Tomi Chat agent\nanswers from the plan\ntools: look_up_medicine,\nask_care_team,\nask_to_move_visit", "tomi", size=7.2)
arrow(ax, (33.5, 28), (33.5, 20.2), "question / hello", side="right", fontsize=6.6)
box(ax, 50, 8, 21, 12, "Reply guards (code)\nno advice, no number off\nthe plan; medical question\n-> care team, always", "code", size=7.2)
arrow(ax, (43, 14), (50, 14))
box(ax, 76, 8, 23, 12, "Language agent\n-> reply in the patient's\nlanguage (number check)\n-> patient", "agent", size=7.2)
arrow(ax, (71, 14), (76, 14))
box(ax, 76, 28, 23, 10, "Read-only knowledge\nMedlinePlus / FDA label\n(only medicines on the plan)", "data", size=7.2)
ax.plot([40, 40, 73.5, 73.5], [20, 23.5, 23.5, 31], color=LINE, lw=1.2, solid_joinstyle="miter")
arrow(ax, (73.5, 31), (76, 31))
ax.text(57, 24.6, "look_up_medicine (read-only)", ha="center", fontsize=6.6, color=MUTED, style="italic")
legend(ax, 1, 57.5, [("agent", "Foundry agent"), ("code", "Plain code"), ("red", "Red-flag path"), ("human", "People")])
save(fig, "fig3-message-flow.png")


# ---------- Figure 4: one real trace (demo run, 9 Dec 2026, trace 273a19fa...)
spans = [  # name, start offset s, duration s, version, tokens in/out
    ("careloop discharge_pipeline", 0.0, 29.59, None, None),
    ("invoke_agent careloop-care-plan", 0.0, 20.14, "v2", (997, 1058)),
    ("invoke_agent careloop-plan-verifier", 20.15, 4.07, "v2", (1007, 899)),
    ("invoke_agent careloop-language", 24.25, 2.21, "v2", (331, 347)),
    ("invoke_agent careloop-language", 26.48, 2.90, "v2", (331, 357)),
]
fig, ax = plt.subplots(figsize=(10, 2.9), dpi=200)
for i, (name, start, dur, version, tokens) in enumerate(spans):
    y = len(spans) - 1 - i
    color = "#A9B8C2" if i == 0 else LINE
    ax.barh(y, dur, left=start, height=0.56, color=color, edgecolor="white", linewidth=2)
    label = f"{dur:.1f} s" + (f"  ·  {version}  ·  {tokens[0]} in / {tokens[1]} out tokens" if tokens else "  (whole run)")
    inside = dur > 12
    ax.text(start + (0.4 if inside else dur + 0.35), y, label, va="center", fontsize=7.6,
            color="white" if inside and i else INK)
    ax.text(-0.5, y, name, va="center", ha="right", fontsize=7.8, color=INK)
ax.set_yticks([])
ax.set_xlim(0, 33)
ax.set_xlabel("seconds from the start of the run", fontsize=8, color=MUTED)
for side in ("top", "right", "left"):
    ax.spines[side].set_visible(False)
ax.spines["bottom"].set_color("#C9C4D3")
ax.tick_params(colors=MUTED, labelsize=7.5)
ax.grid(axis="x", color="#ECEAF0", linewidth=0.8)
ax.set_axisbelow(True)
save(fig, "fig4-trace.png")


# ---------- Figure 5: evaluation in the lifecycle
fig, ax = canvas(10, 3.6)
ax.set_ylim(0, 29)
loop = [
    ("Change\nprompt, model,\ntool or rule", "data"),
    ("PR check\n256 tests +\noffline eval", "code"),
    ("Model\nevaluation\n4 datasets,\n59 agent runs", "agent"),
    ("bootstrap\nnew pinned\nagent versions", "azure"),
    ("Monitor\ntraces, guard\nrejections,\nerrors, tokens", "azure"),
    ("New test case\nfrom each\nfailure", "red"),
]
w, gap = 14.2, 2.4
for i, (text, kind) in enumerate(loop):
    x = 1 + i * (w + gap)
    box(ax, x, 12, w, 14, text, kind, size=7.0)
    if i:
        arrow(ax, (x - gap + 0.1, 19), (x - 0.1, 19))
arrow(ax, (1 + 5 * (w + gap) + w / 2, 12), (1 + w / 2, 12), "", rad=-0.18)
ax.text(50, 2.2, "A set below its target fails the check and blocks the merge.", ha="center", fontsize=7.6, color=MUTED, style="italic")
save(fig, "fig5-lifecycle.png")
print("figures:", sorted(p.name for p in OUT.iterdir()))
