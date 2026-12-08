"""Spreads the shots over the Google accounts.

Each account works through the shots one after another (with a pause); several accounts work at the same time.
When Flow says an account is out of credits, that account is retired for the day and its current shot goes back
to the queue for the next account. Finished shots are kept on disk, so a run can be resumed tomorrow."""
from __future__ import annotations

import queue
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .accounts import Account, BudgetStore
from .flow_client import FlowBlocked, FlowClient, LoginRequired, QuotaExhausted, Stopped


def segment_path(out_dir: Path, index: int) -> Path:
    return Path(out_dir) / "segments" / f"segment_{index:02d}.mp4"


@dataclass
class GenerationReport:
    total: int
    missing: list = field(default_factory=list)
    errors: dict = field(default_factory=dict)
    exhausted: list = field(default_factory=list)
    login_needed: list = field(default_factory=list)
    blocked: list = field(default_factory=list)  # accounts Flow's protection refused (left alone for the day)

    @property
    def complete(self) -> bool:
        return not self.missing


def generate_all(
    prompts: list[str],
    out_dir: Path,
    accounts: list[Account],
    client_factory: Callable[[Account], FlowClient],
    budget: BudgetStore,
    *,
    parallel: int = 2,
    pause: float = 0.0,
    max_attempts: int = 3,
    log: Callable[[str], None] = print,
    progress: Callable[[int, int], None] | None = None,
    stop: threading.Event | None = None,
) -> GenerationReport:
    stop = stop or threading.Event()
    total = len(prompts)
    (Path(out_dir) / "segments").mkdir(parents=True, exist_ok=True)
    todo = [i for i in range(1, total + 1) if not segment_path(out_dir, i).exists()]
    log(f"Shots: {total}; already done: {total - len(todo)}; to generate: {len(todo)}.")

    q: queue.Queue = queue.Queue()
    for i in todo:
        q.put(i)
    lock = threading.Lock()
    attempts: dict = defaultdict(int)
    report = GenerationReport(total)
    done = [total - len(todo)]
    if progress:
        progress(done[0], total)

    def work(account: Account) -> None:
        if budget.is_exhausted(account.name):
            log(f"[{account.name}] already out of credits today, skipped.")
            return
        client = client_factory(account)
        try:
            client.open()
        except LoginRequired as exc:
            client.close()
            with lock:
                report.login_needed.append(account.name)
            log(f"[{account.name}] {exc}")
            return
        except Exception as exc:  # FlowError or anything unexpected: this account is skipped, the others carry on
            client.close()
            log(f"[{account.name}] cannot start: {exc}")
            return
        try:
            while not stop.is_set():
                try:
                    idx = q.get_nowait()
                except queue.Empty:
                    return
                path = segment_path(out_dir, idx)
                tmp = path.with_suffix(".part.mp4")
                try:
                    log(f"[{account.name}] shot {idx}: generating...")
                    client.generate(prompts[idx - 1], tmp)
                    tmp.replace(path)
                    budget.add(account.name)
                    with lock:
                        done[0] += 1
                        report.errors.pop(idx, None)
                    log(f"[{account.name}] shot {idx}: done ({done[0]}/{total}).")
                    if progress:
                        progress(done[0], total)
                    if pause and not q.empty() and stop.wait(pause):
                        return
                except QuotaExhausted as exc:
                    budget.mark_exhausted(account.name)
                    q.put(idx)
                    with lock:
                        report.exhausted.append(account.name)
                    log(f"[{account.name}] out of credits ({exc}). Shot {idx} goes to another account.")
                    return
                except Stopped:
                    log(f"[{account.name}] stopped.")
                    return
                except FlowBlocked as exc:
                    budget.mark_blocked(account.name)
                    q.put(idx)
                    with lock:
                        report.blocked.append(account.name)
                    log(f"[{account.name}] BLOCKED by Flow: {exc}")
                    return
                except LoginRequired as exc:
                    q.put(idx)
                    with lock:
                        report.login_needed.append(account.name)
                    log(f"[{account.name}] {exc}")
                    return
                except Exception as exc:  # FlowError or anything unexpected: count it, retry, never crash the run
                    with lock:
                        attempts[idx] += 1
                        n = attempts[idx]
                        report.errors[idx] = str(exc)
                    if n < max_attempts:
                        q.put(idx)
                        log(f"[{account.name}] shot {idx} failed ({exc}); will retry ({n}/{max_attempts}).")
                    else:
                        log(f"[{account.name}] shot {idx} failed {n} times; giving up on it: {exc}")
        finally:
            client.close()

    for _ in range(3):  # a re-queued shot may appear after other accounts already finished: one more pass
        candidates = [a for a in accounts if not budget.is_exhausted(a.name) and a.name not in report.login_needed]
        if q.empty() or not candidates or stop.is_set():
            break
        with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
            list(pool.map(work, candidates))

    report.missing = [i for i in range(1, total + 1) if not segment_path(out_dir, i).exists()]
    report.exhausted = sorted(set(report.exhausted))
    report.login_needed = sorted(set(report.login_needed))
    report.blocked = sorted(set(report.blocked))
    return report
