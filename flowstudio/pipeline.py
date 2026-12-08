"""The whole run: plan the story -> generate every 8-second shot in Flow -> stitch.

Output folder (Documents\\FlowStudio\\<date>_<title>\\):  segments\\segment_01.mp4 ...  final.mp4  plan.json  prompts.txt
"""
from __future__ import annotations

import json
import math
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from .accounts import BudgetStore, make_accounts
from .audio import SHOT_SECONDS, synthesize_shot
from .config import Settings, default_output_root
from .flow_client import FakeFlowClient, PlaywrightFlowClient
from .llm import GeminiClient
from .planner import MockLLM, Plan, SEGMENT_SECONDS, build_plan, segment_count
from .scheduler import GenerationReport, generate_all, segment_path
from .selectors import load_selectors
from .stitch import natural_key, stitch
from .subtitles import SubLine, build_ass, build_srt
from .tts import SilentTTS, get_tts_provider

Log = Callable[[str], None]
Progress = Callable[[float, str], None]


@dataclass
class RunResult:
    out_dir: Path
    plan: Plan | None
    final: Path | None
    report: GenerationReport | None


def slugify(text: str, limit: int = 40) -> str:
    return re.sub(r"[^\w-]+", "_", text, flags=re.U).strip("_")[:limit] or "video"


def estimate(settings: Settings, total_seconds: int, accounts_count: int | None = None) -> dict:
    """What the requested video costs in Flow credits and how many accounts / days it needs (an estimate)."""
    n = segment_count(total_seconds)
    k = len(settings.active_accounts()) if accounts_count is None else accounts_count
    per = settings.clips_per_account_per_day()
    return {
        "segments": n,
        "credits": n * settings.credits_per_clip,
        "per_account_day": per,
        "capacity_today": k * per,
        "accounts_needed": math.ceil(n / per),
        "days": math.ceil(n / (per * k)) if k else None,
    }


def _prompts_text(plan: Plan) -> str:
    head = f"{plan.title}\n{plan.logline}\n"
    body = "\n\n".join(f"=== Segment {s.index} ({SEGMENT_SECONDS} s) ===\n{s.prompt}" for s in plan.segments)
    return f"{head}\n{body}\n"


def _accounts(settings: Settings, demo: bool):
    names = settings.active_accounts()
    if demo and not names:
        names = ["Demo 1", "Demo 2", "Demo 3"]
    return make_accounts(names)


def _default_factory(settings: Settings, demo: bool, plan: Plan, stop=None, log=None):
    if demo:
        return lambda account: FakeFlowClient(account, capacity=settings.clips_per_account_per_day(), delay=0.3,
                                              vertical=plan.vertical)
    selectors = load_selectors()
    return lambda account: PlaywrightFlowClient(
        account, selectors, timeout=settings.generation_timeout, vertical=plan.vertical,
        hidden=settings.hide_windows, stop=stop, log=log)


def _dialogue_track(plan: Plan, out_dir: Path, settings: Settings, demo: bool, log: Log):
    """The program voices and captions the dialogue (the clips themselves carry no speech).
    Returns (voice WAV per shot or None, subtitle lines). Without a voiceover only the timing is computed."""
    if not plan.voiceover:
        return None, []
    real = settings.voiceover != "none" and not demo
    provider = get_tts_provider(settings) if real else SilentTTS()
    wavs, subs = [], []
    for seg in plan.segments:
        lines = [(plan.voice_of(d["speaker"]), d["text"]) for d in seg.dialogue]
        shot = synthesize_shot(seg.index, lines, provider, out_dir / "audio")
        for warning in shot.warnings:
            log(warning)
        wavs.append(shot.wav_path if lines else None)
        offset = (seg.index - 1) * SHOT_SECONDS
        subs += [SubLine(offset + t.start, offset + t.end, t.text) for t in shot.lines]
    return (wavs if real else None), subs


def _generate_and_stitch(plan: Plan, out_dir: Path, settings: Settings, *, demo: bool, log: Log, progress: Progress,
                         stop, client_factory, budget) -> RunResult:
    accounts = _accounts(settings, demo)
    if not accounts and any(not segment_path(out_dir, i).exists() for i in range(1, len(plan.segments) + 1)):
        raise ValueError("Add at least one Google account (profile name) first.")
    if budget is None and demo:  # the demo pretends it is a new day on every run
        (out_dir / "budget_demo.json").unlink(missing_ok=True)
    budget = budget or BudgetStore(out_dir / "budget_demo.json" if demo else None)
    factory = client_factory or _default_factory(settings, demo, plan, stop, log)

    report = generate_all(
        plan.prompts(), out_dir, accounts, factory, budget,
        parallel=settings.parallel_accounts, pause=0 if demo else settings.pause_seconds, log=log,
        progress=lambda d, t: progress(0.1 + 0.75 * d / t, f"Segments: {d}/{t}"), stop=stop,
    )
    if not report.complete:
        log(f"Not finished: missing segments {report.missing}. Finished segments are saved.")
        if report.exhausted:
            log(f"Out of credits today: {', '.join(report.exhausted)}.")
        if report.login_needed:
            log(f"Not signed in: {', '.join(report.login_needed)} (press 'Sign in').")
        if report.blocked:
            log(f"Flow's protection refused automated use on: {', '.join(report.blocked)}. The program does not bypass "
                "it. Manual mode: press 'Prompts...', generate the shots in Flow in a normal Chrome window, download "
                "them, then press 'Add clips...'. Leave these accounts alone for now.")
        log("Press 'Continue...' and choose this folder later (or add accounts) to generate the rest and stitch.")
        return RunResult(out_dir, plan, None, report)

    progress(0.85, "Voiceover and subtitles...")
    size = settings.output_size(plan.vertical)
    work = out_dir / "work"
    work.mkdir(parents=True, exist_ok=True)
    voices, sub_lines = _dialogue_track(plan, out_dir, settings, demo, log)
    ass = None
    if settings.subtitles and sub_lines:
        ass = work / "subtitles.ass"
        ass.write_text(build_ass(sub_lines, size, settings.subtitle_font), encoding="utf-8")
        (out_dir / "subtitles.srt").write_text(build_srt(sub_lines), encoding="utf-8")
    progress(0.9, "Stitching the final video...")
    clips = [segment_path(out_dir, i) for i in range(1, len(plan.segments) + 1)]
    final = stitch(clips, out_dir / "final.mp4", work, total_seconds=plan.total_seconds, size=size, voices=voices,
                   subtitles=ass, cover=plan.vertical, log=log, fit_seconds=float(SHOT_SECONDS))
    progress(1.0, "Done")
    log(f"Done: {final}")
    return RunResult(out_dir, plan, final, report)


def run_new(settings: Settings, idea: str, total_seconds: int, *, demo: bool = False, prompts_only: bool = False,
            log: Log = print, progress: Progress = lambda f, m: None, stop: threading.Event | None = None,
            out_root: Path | None = None, llm=None, client_factory=None, budget: BudgetStore | None = None) -> RunResult:
    n = segment_count(total_seconds)
    log(f"Requested {total_seconds} s -> {n} segments of {SEGMENT_SECONDS} s.")
    progress(0.02, "Planning the story...")
    llm = llm or (MockLLM() if demo else GeminiClient(settings.gemini_api_key, settings.gemini_model, settings.fallback_models()))
    plan = build_plan(llm, idea, total_seconds, style=settings.style, vertical=settings.vertical,
                      voiceover=settings.handles_dialogue())
    out_dir = Path(out_root or default_output_root()) / f"{datetime.now():%Y%m%d_%H%M%S}_{slugify(plan.title)}"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "plan.json").write_text(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "prompts.txt").write_text(_prompts_text(plan), encoding="utf-8")
    log(f"Story: {plan.title}. Prompts saved to {out_dir / 'prompts.txt'}")
    progress(0.1, "Story ready")
    if prompts_only:
        progress(1.0, "Prompts ready")
        return RunResult(out_dir, plan, None, None)
    return _generate_and_stitch(plan, out_dir, settings, demo=demo, log=log, progress=progress, stop=stop,
                                client_factory=client_factory, budget=budget)


def resume_run(settings: Settings, out_dir: Path, *, demo: bool = False, log: Log = print,
               progress: Progress = lambda f, m: None, stop=None, client_factory=None, budget=None) -> RunResult:
    """Generate the missing segments of an earlier run (plan.json) and stitch when everything is there."""
    out_dir = Path(out_dir)
    plan_file = out_dir / "plan.json"
    if not plan_file.exists():
        raise ValueError("This folder has no plan.json: choose a folder created by FlowStudio.")
    plan = Plan.from_dict(json.loads(plan_file.read_text(encoding="utf-8")))
    log(f"Continuing: {plan.title}")
    return _generate_and_stitch(plan, out_dir, settings, demo=demo, log=log, progress=progress, stop=stop,
                                client_factory=client_factory, budget=budget)


def import_clips(out_dir: Path, files: list, log: Log = print) -> tuple[list[int], list[int]]:
    """Manual mode: put clips you generated by hand in Flow into the free segment slots of a run.
    Order: by the number at the end of the file names if all have one, otherwise by the time they were saved.
    Returns (filled slots, slots still missing)."""
    import shutil

    out_dir = Path(out_dir)
    plan_file = out_dir / "plan.json"
    if not plan_file.exists():
        raise ValueError("This folder has no plan.json: choose a folder created by FlowStudio.")
    total = len(Plan.from_dict(json.loads(plan_file.read_text(encoding="utf-8"))).segments)
    missing = [i for i in range(1, total + 1) if not segment_path(out_dir, i).exists()]
    files = [Path(f) for f in files]
    numbers = [re.search(r"(\d+)\s*$", f.stem) for f in files]
    if files and all(numbers) and len({int(m.group(1)) for m in numbers}) == len(files):
        ordered, how = sorted(files, key=lambda f: int(re.search(r"(\d+)\s*$", f.stem).group(1))), "by the number in the name"
    else:
        ordered, how = sorted(files, key=lambda f: (f.stat().st_mtime, natural_key(f))), "by the time they were saved"
    log(f"Placing {len(ordered)} clip(s) into free slots {missing} ({how}).")
    filled = []
    for slot, src in zip(missing, ordered):
        dst = segment_path(out_dir, slot)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        log(f"  segment_{slot:02d}  <-  {src.name}")
        filled.append(slot)
    if len(ordered) > len(missing):
        log(f"{len(ordered) - len(missing)} extra clip(s) were ignored: the run has only {len(missing)} free slot(s).")
    return filled, [i for i in missing if i not in filled]


def stitch_folder(folder: Path, total_seconds: int | None = None, log: Log = print) -> Path:
    """Join any folder of MP4 clips (for example clips you made by hand in Flow), in natural file-name order."""
    folder = Path(folder)
    clips = sorted((p for p in folder.glob("*.mp4") if not p.name.lower().startswith("final")), key=natural_key)
    if not clips:
        raise ValueError("The folder has no .mp4 files.")
    out = folder / "final_stitched.mp4"
    log(f"Stitching {len(clips)} clips from {folder}")
    return stitch(clips, out, folder / "work", total_seconds=total_seconds)
